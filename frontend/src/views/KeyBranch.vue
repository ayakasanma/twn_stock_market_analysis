<template>
  <div class="key-branch">
    <div class="tabs card" role="tablist" aria-label="關鍵分點模式">
      <button type="button" role="tab" :aria-selected="tab === 'screen'" :class="{ active: tab === 'screen' }" @click="tab = 'screen'">關鍵分點（每日掃描）</button>
      <button type="button" role="tab" :aria-selected="tab === 'deep'" :class="{ active: tab === 'deep' }" @click="tab = 'deep'">個股深度分析（回測驗證）</button>
    </div>

    <!-- ============== TAB 1 : 每日掃描 ============== -->
    <div v-if="tab === 'screen'" class="card">
      <h2>關鍵分點（每日掃描）</h2>
      <p class="muted">
        依關鍵分點心法篩選：連續買超、Top3 分點集中度、累積淨買，並避開隔日沖分點主導（會扣分）。
      </p>
      <div class="filters">
        <label>觀察天數
          <input type="number" min="5" max="30" v-model.number="lookback" :disabled="isStaticApiMode" />
        </label>
        <label>累積淨買門檻(張)
          <input type="number" min="50" step="50" v-model.number="minTotalNet" :disabled="isStaticApiMode" />
        </label>
        <label>集中度下限
          <input type="number" min="0.05" max="0.95" step="0.05" v-model.number="minConcentration" :disabled="isStaticApiMode" />
        </label>
        <button :disabled="loading" @click="fetchData(true)">{{ loading ? "載入中…" : "重新載入" }}</button>
      </div>
      <p v-if="error" class="error">{{ error }}</p>
      <p v-else-if="asOf" class="muted">基準日：{{ asOf }}（共 {{ items.length }} 檔）</p>

      <div v-if="items.length" class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>代碼</th>
            <th>名稱</th>
            <th>機會分數</th>
            <th>排序依據說明</th>
            <th>累積淨買</th>
            <th>連續買超日</th>
            <th>Top3 集中度</th>
            <th>Top1 分點</th>
            <th>分點屬性</th>
            <th>隔日沖風險</th>
            <th>深度分析</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in items" :key="r.stock_id + ':' + r.top_branch_id">
            <td>{{ r.stock_id }}</td>
            <td>
              <router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name }}</router-link>
            </td>
            <td class="score">{{ r.key_score?.toFixed(2) }}</td>
            <td class="reason">{{ r.reason }}</td>
            <td class="positive">{{ r.total_net?.toLocaleString() }}</td>
            <td>{{ r.buy_days }}/{{ r.active_days }}</td>
            <td>{{ pct(r.top3_concentration) }}</td>
            <td>
              <template v-if="r.top_branch_id">
                <button
                  v-if="!isStaticApiMode"
                  class="link-btn"
                  @click="openOverlay(r.stock_id, r.top_branch_id, r.top_branch_name)"
                >
                  {{ r.top_branch_name || "-" }}
                </button>
                <span v-else>{{ r.top_branch_name || "-" }}</span>
              </template>
              <span v-else>-</span>
              <span class="muted">({{ r.top_branch_id }})</span>
            </td>
            <td>{{ labelNature(r.top_branch_nature) }}</td>
            <td :class="r.next_day_risk ? 'negative' : 'positive'">{{ r.next_day_risk ? "高" : "低" }}</td>
            <td><button class="mini" @click="openDeep(r.stock_id)">回測</button></td>
          </tr>
        </tbody>
      </table>
      </div>
      <p v-else-if="!loading && !error" class="muted">
        尚無符合條件的標的，或目前尚未載入分點資料（`daily_chip`）。可先匯入分點資料後再篩選。
      </p>
    </div>

    <!-- ============== TAB 2 : 個股深度分析 ============== -->
    <div v-else class="card">
      <h2>個股深度分析（回測驗證）</h2>
      <p class="muted">
        對單一股票回看歷史 daily_chip，逐分點算「隔日沖率、T+5 / T+10 前瞻報酬、勝率、近成本分數、集中度」，
        依權證小哥心法綜合打分，找出真正關鍵的分點。
      </p>

      <div class="filters">
        <div class="filter-field">
          <label for="kb-deep-stock">股票代號</label>
          <StockSearch ref="deepSearch" v-model="deep.stockId" input-id="kb-deep-stock" placeholder="代號或名稱，例如台積電" @submit="runDeep()" />
        </div>
        <label>回看天數
          <input type="number" min="60" max="720" step="30" v-model.number="deep.lookbackDays" :disabled="isStaticApiMode" />
        </label>
        <label>前瞻短
          <input type="number" min="1" max="20" v-model.number="deep.fwdShort" :disabled="isStaticApiMode" />
        </label>
        <label>前瞻長
          <input type="number" min="1" max="40" v-model.number="deep.fwdLong" :disabled="isStaticApiMode" />
        </label>
        <label>Top N
          <input type="number" min="5" max="60" step="5" v-model.number="deep.limit" :disabled="isStaticApiMode" />
        </label>
        <button :disabled="deep.loading" @click="submitDeepAnalysis()">
          {{ deep.loading ? "分析中…" : "開始分析" }}
        </button>
        <button v-if="!isStaticApiMode" :disabled="deep.loading || !deep.stockId"
                class="secondary" @click="backfillOne()" title="從永豐主力進出回補該股最近 6 個月歷史">
          補抓歷史
        </button>
      </div>

      <p v-if="deep.error" class="error">{{ deep.error }}</p>

      <div v-if="deep.result" class="deep-result">
        <div class="summary">
          <div>
            <span class="label">{{ deep.result.stock_id }} {{ deep.result.name }}</span>
            <span class="muted">
              · 基準日 {{ deep.result.as_of }}
              · 回看 {{ deep.result.lookback_days }} 日
              <template v-if="deep.result.current_close">
                · 現價 {{ Number(deep.result.current_close).toFixed(2) }}
              </template>
            </span>
          </div>
          <div class="muted note">{{ deep.result.note }}</div>
          <div class="coverage">
            <span :class="coverageClass">分點歷史覆蓋：{{ deep.result.coverage?.days || 0 }} 天
              ({{ deep.result.coverage?.first || "-" }} ~ {{ deep.result.coverage?.last || "-" }})</span>
            <span v-if="needBackfill" class="warn">
              &nbsp;建議先點「補抓歷史」以取得足夠樣本
            </span>
          </div>
        </div>

        <div v-if="deep.result.recent_battle" class="recent-battle-card">
          <div class="battle-title"><strong>近 5 日主要買賣方攻防</strong><span :class="winnerClass(deep.result.recent_battle.winner)">{{ winnerLabel(deep.result.recent_battle.winner) }}</span></div>
          <div class="battle-grid">
            <div class="battle-meter buy">
              <span>買方強度</span><strong>{{ Number(deep.result.recent_battle.buyers?.score || 0).toFixed(1) }}</strong>
              <i><b :style="{ width: `${deep.result.recent_battle.buyers?.score || 0}%` }"></b></i>
              <small>{{ formatLots(deep.result.recent_battle.buyers?.total_lots) }} 張 · 量能占比 {{ Number(deep.result.recent_battle.buyers?.market_volume_pct || 0).toFixed(2) }}%</small>
            </div>
            <div class="battle-meter sell">
              <span>賣方強度</span><strong>{{ Number(deep.result.recent_battle.sellers?.score || 0).toFixed(1) }}</strong>
              <i><b :style="{ width: `${deep.result.recent_battle.sellers?.score || 0}%` }"></b></i>
              <small>{{ formatLots(deep.result.recent_battle.sellers?.total_lots) }} 張 · 量能占比 {{ Number(deep.result.recent_battle.sellers?.market_volume_pct || 0).toFixed(2) }}%</small>
            </div>
          </div>
          <p>{{ deep.result.recent_battle.conclusion }}</p>
          <small>{{ deep.result.recent_battle.method }}</small>
        </div>

        <div v-if="deep.result.recent_buying?.length || deep.result.recent_selling?.length" class="recent-flow">
          <div><span>近 5 日主要買方</span><p><router-link v-for="row in deep.result.recent_buying || []" :key="row.securities_trader_id" :to="branchChartLink(row)">{{ row.securities_trader }} {{ signed(row.recent_5d_net) }} · 強 {{ Number(row.strength_score || 0).toFixed(0) }}</router-link></p></div>
          <div><span>近 5 日主要賣方</span><p><router-link v-for="row in deep.result.recent_selling || []" :key="row.securities_trader_id" :to="branchChartLink(row)">{{ row.securities_trader }} {{ signed(row.recent_5d_net) }} · 強 {{ Number(row.strength_score || 0).toFixed(0) }}</router-link></p></div>
        </div>

        <table v-if="deep.result.branches?.length">
          <thead>
            <tr>
              <th>關鍵度</th>
              <th>分點</th>
              <th>通道性質</th>
              <th>事件數</th>
              <th>樣本信心</th>
              <th>T+{{ deep.fwdShortUsed }} 報酬</th>
              <th>T+{{ deep.fwdShortUsed }} 勝率</th>
              <th>T+{{ deep.fwdLongUsed }} 報酬</th>
              <th>T+{{ deep.fwdLongUsed }} 勝率</th>
              <th>隔日沖率</th>
              <th>累積淨買</th>
              <th>近 5 日</th>
              <th>近 20 日</th>
              <th>最後動作</th>
              <th>分點均價</th>
              <th>近成本</th>
              <th>評分依據</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="b in deep.result.branches" :key="b.securities_trader_id"
                :class="{ keyRow: b.is_key, flipRow: isFlip(b) }">
              <td class="score">
                {{ b.key_score?.toFixed(0) }}
                <span v-if="b.is_key" class="badge">關鍵</span>
                <span v-else-if="isFlip(b)" class="badge flip">隔日沖</span>
              </td>
              <td>
                <button
                  v-if="!isStaticApiMode"
                  class="link-btn"
                  @click="openOverlay(deep.result.stock_id, b.securities_trader_id, b.securities_trader)"
                >
                  {{ b.securities_trader || "-" }}
                </button>
                <router-link v-else :to="branchChartLink(b)" class="branch-chart-link">{{ b.securities_trader || "-" }}</router-link>
                <span class="muted">({{ b.securities_trader_id }})</span>
                <router-link v-if="!isStaticApiMode" :to="branchChartLink(b)" class="branch-chart-link mini-link">K 線疊圖</router-link>
              </td>
              <td>{{ labelNature(b.nature_tag) }}</td>
              <td>{{ b.events }}</td>
              <td>{{ b.confidence_score == null ? "-" : Number(b.confidence_score).toFixed(0) + "%" }}</td>
              <td :class="classForReturn(b.edge_t5)">{{ fmtPct(b.edge_t5) }}</td>
              <td>{{ fmtRate(b.win_rate_t5) }}</td>
              <td :class="classForReturn(b.edge_t10)">{{ fmtPct(b.edge_t10) }}</td>
              <td>{{ fmtRate(b.win_rate_t10) }}</td>
              <td :class="classForFlip(b.overnight_flip_rate)">{{ fmtRate(rateToPct(b.overnight_flip_rate)) }}</td>
              <td :class="b.total_net >= 0 ? 'positive' : 'negative'">
                {{ b.total_net?.toLocaleString() }}
              </td>
              <td :class="classForReturn(b.recent_5d_net)">{{ signed(b.recent_5d_net) }}</td>
              <td :class="classForReturn(b.recent_20d_net)">{{ signed(b.recent_20d_net) }}</td>
              <td>{{ latestAction(b) }}</td>
              <td>{{ b.branch_vwap ? b.branch_vwap.toFixed(2) : "-" }}</td>
              <td>{{ b.near_cost_score == null ? "-" : (b.near_cost_score * 100).toFixed(0) + "%" }}</td>
              <td class="reason">{{ (b.reasons || []).join("；") || "-" }}</td>
            </tr>
          </tbody>
        </table>
        <p v-else class="muted">
          {{ isStaticApiMode ? "區間內尚無該股分點歷史；背景排程會依成交活躍度漸進回補。" : "區間內沒有該股的分點資料，請先補抓歷史。" }}
        </p>
      </div>

      <div v-else class="muted" style="padding-top:.75rem">
        輸入股票代號並按「開始分析」。建議先搭配「補抓歷史」，有 120~180 天樣本才會穩定。
      </div>
    </div>

    <!-- ============== 分點疊圖彈窗 ============== -->
    <div v-if="overlay.open" class="ov-mask" role="dialog" aria-modal="true" :aria-label="`${overlay.stockId} 分點疊圖`" @click.self="closeOverlay">
      <div class="ov-panel">
        <div class="ov-header">
          <div>
            <strong>{{ overlay.stockId }}</strong>
            <span class="muted">／{{ overlay.branchName || "-" }} ({{ overlay.branchId }})</span>
            <span v-if="overlay.result?.anomalies?.length" class="anomaly-summary">
              ｜偵測到
              <span class="sev strong">強 {{ countBySev("strong") }}</span>
              <span class="sev moderate">中 {{ countBySev("moderate") }}</span>
              <span class="sev normal">一般 {{ countBySev("normal") }}</span>
            </span>
          </div>
          <button type="button" class="secondary mini" @click="closeOverlay">關閉</button>
        </div>
        <p class="muted ov-sub">
          顯示最近 {{ overlay.lookbackDays }} 天：上方 K 線、下方分點淨買賣（張），點下方清單可捲動並高亮該事件。
        </p>

        <div v-if="overlay.result" class="ov-filters">
          <div class="fg">
            <span class="fg-label">類型：</span>
            <label v-for="t in overlay.result.type_catalog" :key="t.type" class="chip">
              <input type="checkbox" v-model="overlay.typeFilter[t.type]" @change="applyMarkers" />
              <span :class="['chip-dot', t.direction]"></span>
              {{ t.label }}
            </label>
          </div>
          <div class="fg">
            <span class="fg-label">嚴重度：</span>
            <label v-for="s in overlay.result.severity_catalog" :key="s.severity" class="chip">
              <input type="checkbox" v-model="overlay.sevFilter[s.severity]" @change="applyMarkers" />
              <span :class="['chip-dot', 'sev-' + s.severity]"></span>
              {{ s.label }}
            </label>
          </div>
        </div>

        <p v-if="overlay.error" class="error">{{ overlay.error }}</p>
        <p v-if="overlay.loading" class="loading">載入疊圖資料中…</p>

        <!-- 無論 loading 或 result，容器都保留以便 chart 建立 -->
        <div v-show="overlay.result" ref="overlayKEl" class="ov-chart"></div>
        <div v-show="overlay.result" ref="overlayNetEl" class="ov-chart net"></div>

        <template v-if="overlay.result">
          <div class="ov-events card" v-if="filteredAnomalies.length">
            <h3>異常標註（{{ filteredAnomalies.length }} 筆，點擊定位）</h3>
            <ul class="ev-list">
              <li
                v-for="(a, i) in filteredAnomalies"
                :key="`${a.date}:${a.type}:${i}`"
                :class="[
                  'ev-row',
                  a.direction,
                  `sev-${a.severity}`,
                  { active: overlay.highlightDate === a.date },
                ]"
                @click="focusAnomaly(a)"
              >
                <span class="ev-date">{{ a.date }}</span>
                <span :class="['ev-sev', `sev-${a.severity}`]">{{ a.severity_label }}</span>
                <span :class="['ev-type', a.direction]">{{ a.label }}</span>
                <span class="ev-detail muted">{{ a.detail }}</span>
              </li>
            </ul>
          </div>
          <p v-else-if="overlay.result.anomalies?.length" class="muted">
            此類型 / 嚴重度組合目前無事件，請調整篩選。
          </p>
          <p v-else class="muted">此區間未偵測到明顯異常事件。</p>
        </template>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, shallowRef, onMounted, onUnmounted, computed, reactive, nextTick, watch } from "vue";
import { useRoute } from "vue-router";
import { createChart, ColorType } from "lightweight-charts";
import { cachedFetch, fetchJson, invalidatePrefix, isStaticApiMode } from "../stores/apiCache";
import StockSearch from "../components/StockSearch.vue";

const route = useRoute();
// ---------- Tab 1: 掃描 ----------
const tab = ref("screen");
const loading = ref(false);
const error = ref("");
const asOf = ref("");
const items = shallowRef([]);
const deepSearch = ref(null);

const lookback = ref(10);
const minTotalNet = ref(50);
const minConcentration = ref(0.25);

const apiUrl = computed(
  () =>
    `/api/screen/key-branch?lookback=${lookback.value}&min_total_net=${minTotalNet.value}&min_concentration=${minConcentration.value}`
);

function pct(v) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  return Number.isFinite(n) ? `${(n * 100).toFixed(1)}%` : "-";
}

function labelNature(v) {
  const m = {
    next_day: "隔日沖型",
    retail: "零售通路型",
    company: "公司關聯通道",
    accumulate: "囤貨主力",
    swing: "波段型分點",
    foreign: "外資券商通道",
    trust: "投信通道",
    dealer: "自營通道",
  };
  return m[v] || (v || "-");
}

function signed(v) {
  if (v == null || v === "" || Number.isNaN(Number(v))) return "-";
  const n = Math.round(Number(v));
  return `${n > 0 ? "+" : ""}${n.toLocaleString("zh-TW")}`;
}

function formatLots(v) {
  if (v == null || v === "" || Number.isNaN(Number(v))) return "-";
  return Math.round(Number(v)).toLocaleString("zh-TW");
}

function branchChartLink(row) {
  return {
    path: "/chart",
    query: {
      stock_id: deep.stockId || deep.result?.stock_id || "",
      branch_id: row?.securities_trader_id || "",
    },
  };
}

function winnerLabel(winner) {
  if (winner === "buyers") return "買方勝";
  if (winner === "sellers") return "賣方勝";
  if (winner === "insufficient") return "樣本不足";
  return "多空均衡";
}

function winnerClass(winner) {
  return winner === "buyers" ? "positive" : winner === "sellers" ? "negative" : "muted";
}

function latestAction(b) {
  if (!b?.latest_activity_date) return "-";
  const n = Number(b.latest_net || 0);
  const amount = Math.abs(Math.round(n)).toLocaleString("zh-TW");
  return `${b.latest_activity_date} ${n > 0 ? "買超 +" + amount : n < 0 ? "賣超 " + amount : "持平"}`;
}

async function fetchData(force = false) {
  loading.value = true;
  error.value = "";
  try {
    const url = apiUrl.value;
    const data = await cachedFetch(`key-branch:${url}`, () => fetchJson(url, { force }), { force });
    asOf.value = data.as_of;
    items.value = data.items || [];
  } catch (e) {
    error.value = e.message || "載入失敗";
    items.value = [];
  } finally {
    loading.value = false;
  }
}

// ---------- Tab 2: 個股深度分析 ----------
const deep = reactive({
  stockId: "",
  lookbackDays: 180,
  fwdShort: 5,
  fwdLong: 10,
  limit: 20,
  loading: false,
  error: "",
  result: null,
  fwdShortUsed: 5,
  fwdLongUsed: 10,
});

const overlayKEl = ref(null);
const overlayNetEl = ref(null);
const overlay = reactive({
  open: false,
  loading: false,
  error: "",
  stockId: "",
  branchId: "",
  branchName: "",
  lookbackDays: 180,
  result: null,
  typeFilter: {},
  sevFilter: {},
  highlightDate: "",
});

let ovKChart = null;
let ovKSeries = null;
let ovNetChart = null;
let ovNetSeries = null;
let ovRo = null;
let overlaySeq = 0;
let deepSeq = 0;
let unmounted = false;

// 異常配色（K 線 markers 與清單 badge 共用）
const SEV_STRENGTH = { strong: 2, moderate: 1, normal: 0 };
const COLOR = {
  buy: { strong: "#34c759", moderate: "#2fae56", normal: "#248a3d" },
  sell: { strong: "#ff3b30", moderate: "#e0271c", normal: "#b3261e" },
  highlight: "#ffd43b",
};
function shortTypeText(type) {
  return {
    low_accumulation: "囤",
    defense_buy: "防",
    high_distribution: "出",
    rebound_sell: "倒",
  }[type] || "*";
}

const filteredAnomalies = computed(() => {
  const list = overlay.result?.anomalies || [];
  return list.filter(
    (a) => overlay.typeFilter[a.type] !== false && overlay.sevFilter[a.severity] !== false
  );
});

function countBySev(sev) {
  return (overlay.result?.anomalies || []).filter((a) => a.severity === sev).length;
}

const needBackfill = computed(() => {
  const d = deep.result?.coverage?.days || 0;
  return d > 0 && d < 40;
});
const coverageClass = computed(() => {
  const d = deep.result?.coverage?.days || 0;
  if (d >= 60) return "positive";
  if (d >= 20) return "warn";
  return "negative";
});

function openDeep(sid) {
  tab.value = "deep";
  deep.stockId = sid;
  runDeep(true);
}

function submitDeepAnalysis() {
  if (deep.stockId) {
    runDeep(true);
    return;
  }
  if (deepSearch.value?.submit() === false) {
    deep.error = "請輸入完整代號或名稱，或從搜尋結果選擇股票。";
  }
}

function destroyOverlayCharts() {
  if (ovRo) {
    try { ovRo.disconnect(); } catch (_) {}
    ovRo = null;
  }
  if (ovKChart) {
    ovKChart.remove();
    ovKChart = null;
    ovKSeries = null;
  }
  if (ovNetChart) {
    ovNetChart.remove();
    ovNetChart = null;
    ovNetSeries = null;
  }
}

function closeOverlay() {
  overlaySeq += 1;
  overlay.open = false;
  overlay.loading = false;
  overlay.error = "";
  overlay.result = null;
  overlay.highlightDate = "";
  overlay.typeFilter = {};
  overlay.sevFilter = {};
  destroyOverlayCharts();
}

function buildMarkers() {
  const list = filteredAnomalies.value;
  return list
    .filter((a) => a && a.date)
    .map((a) => {
      const colorMap = COLOR[a.direction] || COLOR.buy;
      const color = overlay.highlightDate === a.date ? COLOR.highlight : (colorMap[a.severity] || colorMap.normal);
      const label = (overlay.highlightDate === a.date ? "★" : "") + shortTypeText(a.type);
      return {
        time: a.date,
        position: a.direction === "buy" ? "belowBar" : "aboveBar",
        color,
        shape: a.direction === "buy" ? "arrowUp" : "arrowDown",
        text: label,
        size: SEV_STRENGTH[a.severity] ?? 1,
      };
    })
    .sort((a, b) => (a.time < b.time ? -1 : a.time > b.time ? 1 : 0));
}

function applyMarkers() {
  if (!ovKSeries) return;
  try { ovKSeries.setMarkers(buildMarkers()); } catch (_) {}
}

function buildOverlayCharts() {
  destroyOverlayCharts();
  const kEl = overlayKEl.value;
  const netEl = overlayNetEl.value;
  if (!overlay.result?.bars?.length || !kEl || !netEl) return;

  const baseOpts = {
    layout: {
      background: { type: ColorType.Solid, color: "#ffffff" },
      textColor: "#48484d",
    },
    grid: {
      vertLines: { color: "#f0f0f2" },
      horzLines: { color: "#f0f0f2" },
    },
    rightPriceScale: { borderColor: "#e2e2e6" },
    timeScale: { borderColor: "#e2e2e6" },
  };
  const kWidth = kEl.clientWidth || kEl.offsetWidth || 900;
  const netWidth = netEl.clientWidth || netEl.offsetWidth || 900;

  ovKChart = createChart(kEl, { ...baseOpts, width: kWidth, height: 320 });
  ovKSeries = ovKChart.addCandlestickSeries({
    upColor: "#ff3b30",
    downColor: "#34c759",
    borderVisible: false,
    wickUpColor: "#ff3b30",
    wickDownColor: "#34c759",
  });
  const kData = overlay.result.bars
    .map((b) => ({
      time: b.date,
      open: Number(b.open),
      high: Number(b.high),
      low: Number(b.low),
      close: Number(b.close),
    }))
    .sort((a, b) => (a.time < b.time ? -1 : a.time > b.time ? 1 : 0));
  const kUniq = [];
  for (const b of kData) {
    if (!kUniq.length || kUniq[kUniq.length - 1].time !== b.time) kUniq.push(b);
  }
  ovKSeries.setData(kUniq);
  applyMarkers();
  ovKChart.timeScale().fitContent();

  ovNetChart = createChart(netEl, { ...baseOpts, width: netWidth, height: 180 });
  ovNetSeries = ovNetChart.addHistogramSeries({
    priceFormat: { type: "volume" },
    priceLineVisible: false,
    lastValueVisible: false,
  });
  const netData = (overlay.result.net_series || [])
    .map((x) => ({
      time: x.date,
      value: Number(x.net || 0),
      color: Number(x.net || 0) >= 0 ? "#34c759" : "#ff3b30",
    }))
    .sort((a, b) => (a.time < b.time ? -1 : a.time > b.time ? 1 : 0));
  const netUniq = [];
  for (const n of netData) {
    if (!netUniq.length || netUniq[netUniq.length - 1].time !== n.time) netUniq.push(n);
  }
  ovNetSeries.setData(netUniq);
  ovNetChart.timeScale().fitContent();

  // 雙圖時間軸同步（含 re-entrancy 防護，避免彼此互相觸發 ping-pong）
  let syncingRange = false;
  ovKChart.timeScale().subscribeVisibleLogicalRangeChange((r) => {
    if (syncingRange || !r || !ovNetChart) return;
    syncingRange = true;
    try { ovNetChart.timeScale().setVisibleLogicalRange(r); } catch (_) {}
    finally { syncingRange = false; }
  });
  ovNetChart.timeScale().subscribeVisibleLogicalRangeChange((r) => {
    if (syncingRange || !r || !ovKChart) return;
    syncingRange = true;
    try { ovKChart.timeScale().setVisibleLogicalRange(r); } catch (_) {}
    finally { syncingRange = false; }
  });

  ovRo = new ResizeObserver(() => {
    if (ovKChart && overlayKEl.value) ovKChart.applyOptions({ width: overlayKEl.value.clientWidth });
    if (ovNetChart && overlayNetEl.value) ovNetChart.applyOptions({ width: overlayNetEl.value.clientWidth });
  });
  ovRo.observe(kEl);
  ovRo.observe(netEl);
}

function focusAnomaly(a) {
  if (!ovKChart || !a?.date) return;
  overlay.highlightDate = overlay.highlightDate === a.date ? "" : a.date;
  applyMarkers();
  if (!overlay.highlightDate) return;
  const bars = overlay.result?.bars || [];
  const idx = bars.findIndex((b) => b.date === a.date);
  if (idx < 0) return;
  const win = 18;
  const from = bars[Math.max(0, idx - win)].date;
  const to = bars[Math.min(bars.length - 1, idx + win)].date;
  try { ovKChart.timeScale().setVisibleRange({ from, to }); } catch (_) {}
  try { ovNetChart?.timeScale()?.setVisibleRange({ from, to }); } catch (_) {}
}

async function openOverlay(stockId, branchId, branchName) {
  if (!stockId || !branchId) return;
  const seq = ++overlaySeq;
  destroyOverlayCharts();
  overlay.open = true;
  overlay.loading = true;
  overlay.error = "";
  overlay.stockId = stockId;
  overlay.branchId = branchId;
  overlay.branchName = branchName || "";
  overlay.result = null;
  overlay.highlightDate = "";
  try {
    const qs = new URLSearchParams({
      securities_trader_id: branchId,
      lookback_days: String(overlay.lookbackDays),
    }).toString();
    const url = `/api/stocks/${encodeURIComponent(stockId)}/branch-overlay?${qs}`;
    const data = await cachedFetch(`branch-overlay:${url}`, () => fetchJson(url, { force: true }), { force: true });
    if (seq !== overlaySeq || !overlay.open || unmounted) return;

    // 初始化 type/severity 篩選（預設全開）
    const tf = {};
    for (const t of data.type_catalog || []) tf[t.type] = true;
    const sf = {};
    for (const s of data.severity_catalog || []) sf[s.severity] = true;
    overlay.typeFilter = tf;
    overlay.sevFilter = sf;

    overlay.result = data;
  } catch (e) {
    if (seq !== overlaySeq || !overlay.open || unmounted) return;
    overlay.error = e.message || "載入分點疊圖失敗";
    overlay.result = null;
  } finally {
    if (seq === overlaySeq && !unmounted) overlay.loading = false;
  }

  // 關閉 loading 後 DOM 才會掛上 ov-chart 容器；先等兩個 tick + rAF，再建圖
  if (seq === overlaySeq && overlay.open && overlay.result && !unmounted) {
    await nextTick();
    await new Promise((r) => requestAnimationFrame(r));
    await nextTick();
    if (seq === overlaySeq && overlay.open && overlay.result && !unmounted) {
      buildOverlayCharts();
    }
  }
}

async function runDeep(force = false) {
  const sid = String(deep.stockId || "").trim();
  if (!sid) return;
  const seq = ++deepSeq;
  deep.loading = true;
  deep.error = "";
  const reqFwdShort = deep.fwdShort;
  const reqFwdLong = deep.fwdLong;
  const qs = new URLSearchParams({
    lookback_days: deep.lookbackDays,
    fwd_short: reqFwdShort,
    fwd_long: reqFwdLong,
    limit: deep.limit,
  }).toString();
  const url = isStaticApiMode
    ? `/api/stocks/${encodeURIComponent(sid)}/analysis`
    : `/api/stocks/${encodeURIComponent(sid)}/key-branches?${qs}`;
  try {
    const data = await cachedFetch(`key-branch-deep:${url}`, () => fetchJson(url, { force }), { force });
    if (seq !== deepSeq || unmounted) return;
    deep.fwdShortUsed = isStaticApiMode ? 5 : reqFwdShort;
    deep.fwdLongUsed = isStaticApiMode ? 10 : reqFwdLong;
    deep.result = isStaticApiMode ? data?.key_branches || null : data;
  } catch (e) {
    if (seq !== deepSeq || unmounted) return;
    deep.error = e.message || "分析失敗";
    deep.result = null;
  } finally {
    if (seq === deepSeq && !unmounted) deep.loading = false;
  }
}

async function backfillOne() {
  if (!deep.stockId) return;
  deep.loading = true;
  deep.error = "";
  try {
    const end = new Date();
    const start = new Date();
    start.setMonth(start.getMonth() - 6);
    const s = start.toISOString().slice(0, 10);
    const e = end.toISOString().slice(0, 10);
    const url = `/api/data/load-sinotrade-mainforce-history?stock_ids=${encodeURIComponent(
      deep.stockId
    )}&start=${s}&end=${e}&weekdays_only=true`;
    await fetchJson(url, { method: "POST" });
    invalidatePrefix(`key-branch-deep:/api/stocks/${deep.stockId}`);
    await runDeep(true);
  } catch (err) {
    deep.error = err.message || "補抓失敗";
  } finally {
    deep.loading = false;
  }
}

function fmtPct(v) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  return Number.isFinite(n) ? `${n >= 0 ? "+" : ""}${n.toFixed(2)}%` : "-";
}
function fmtRate(v) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  return Number.isFinite(n) ? `${n.toFixed(1)}%` : "-";
}
function rateToPct(v) {
  return v == null || v === "" ? null : Number(v) * 100;
}
function classForReturn(v) {
  if (v == null || v === "") return "muted";
  return Number(v) >= 0 ? "positive" : "negative";
}
function classForFlip(v) {
  if (v == null || v === "") return "muted";
  if (Number(v) >= 0.7) return "negative";
  if (Number(v) >= 0.5) return "warn";
  return "positive";
}
function isFlip(b) {
  return (b?.overnight_flip_rate ?? 0) >= 0.7;
}

function applyRouteQuery() {
  const qTab = String(route.query.tab || "");
  const sid = String(route.query.stock_id || "").trim();
  if (qTab === "deep" || sid) {
    tab.value = "deep";
  }
  if (sid) {
    deep.stockId = sid;
    runDeep(false);
  }
}

function onOverlayKeydown(event) {
  if (event.key === "Escape" && overlay.open) closeOverlay();
}

onMounted(() => {
  window.addEventListener("keydown", onOverlayKeydown);
  fetchData(false);
  applyRouteQuery();
});

watch(() => route.query, applyRouteQuery);

onUnmounted(() => {
  unmounted = true;
  window.removeEventListener("keydown", onOverlayKeydown);
  destroyOverlayCharts();
});
</script>

<style scoped>
.tabs { display: flex; flex-wrap: wrap; gap: .5rem; padding: .35rem .5rem; }
.tabs button {
  background: transparent; color: var(--muted); border: 1px solid var(--border-strong);
  padding: .4rem .9rem; border-radius: 999px; cursor: pointer; font-size: .9rem;
}
.tabs button.active { background: var(--accent); color: #fff; border-color: var(--accent); }

.filters { display: flex; gap: 0.75rem; align-items: center; flex-wrap: wrap; margin-bottom: 0.75rem; }
.filters label { font-size: 0.85rem; color: var(--muted); display: inline-flex; align-items: center; gap: 0.3rem; }
.filter-field { display: inline-flex; align-items: center; gap: 0.4rem; flex-wrap: wrap; }
.filters input { width: 110px; }
.reason { max-width: 360px; }
.table-wrap { overflow-x: auto; max-width: 100%; }
.table-wrap table { min-width: 1120px; }
.deep-result { overflow-x: auto; }
.deep-result table { min-width: 1500px; }
.recent-flow { display: grid; grid-template-columns: 1fr 1fr; gap: .6rem; margin-bottom: .7rem; }
.recent-flow > div { padding: .55rem; background: var(--panel); }
.recent-flow span { color: var(--muted); font-size: .72rem; }
.recent-flow p { display: flex; flex-wrap: wrap; gap: .35rem .7rem; margin: .3rem 0 0; }
.recent-flow a { color: var(--accent); font-size: .76rem; text-decoration: underline; }
.recent-battle-card { margin: 0 0 0.75rem; padding: 0.75rem; border: 1px solid var(--border); background: var(--panel); }
.battle-title { display: flex; justify-content: space-between; align-items: center; gap: 0.75rem; }
.battle-title span { font-size: 0.82rem; font-weight: 800; }
.battle-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0.8rem; margin-top: 0.65rem; }
.battle-meter { display: grid; grid-template-columns: 1fr auto; gap: 0.25rem 0.5rem; }
.battle-meter > span, .battle-meter > small { color: var(--muted); font-size: 0.72rem; }
.battle-meter > i { grid-column: 1 / -1; height: 7px; overflow: hidden; background: var(--panel-2); }
.battle-meter > i > b { display: block; height: 100%; max-width: 100%; background: var(--positive); }
.battle-meter.sell > i > b { background: var(--negative); }
.recent-battle-card > p { margin: 0.65rem 0 0.2rem; color: var(--text-2); font-size: 0.82rem; }
.recent-battle-card > small { color: var(--muted); font-size: 0.7rem; }
.branch-chart-link { color: var(--accent); font-weight: 700; }
.mini-link { margin-left: 0.4rem; font-size: 0.7rem; font-weight: 500; }

button.mini {
  padding: .25rem .6rem; font-size: .8rem;
}

.deep-result .summary {
  padding: .5rem .25rem .75rem; border-bottom: 1px dashed var(--border-strong);
  margin-bottom: .75rem; display: flex; flex-direction: column; gap: .25rem;
}
.deep-result .summary .label { font-weight: 700; font-size: 1.05rem; margin-right: .5rem; }
.deep-result .summary .note { font-size: .85rem; }
.coverage { font-size: .85rem; }

tr.keyRow { background: var(--positive-weak); }
tr.flipRow { background: var(--negative-weak); }
.badge {
  display: inline-block; padding: 1px 8px; margin-left: 4px;
  border-radius: 999px; font-size: .7rem; background: var(--positive); color: #fff;
}
.badge.flip { background: var(--negative); }

.link-btn {
  background: transparent;
  border: none;
  color: var(--accent);
  text-decoration: underline;
  cursor: pointer;
  padding: 0;
  font-size: inherit;
}
.link-btn:hover { color: var(--accent-hover); }

@media (max-width: 720px) {
  .battle-grid, .recent-flow { grid-template-columns: 1fr; }
}

.ov-mask {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.35);
  backdrop-filter: blur(4px);
  display: flex;
  justify-content: center;
  align-items: flex-start;
  padding: 3vh 16px;
  z-index: 1200;
}
.ov-panel {
  width: min(1100px, 96vw);
  max-height: 94vh;
  overflow: auto;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow-lg);
  padding: 16px;
}
.ov-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.ov-sub { margin: 6px 0 10px; font-size: 0.85rem; }
.ov-chart {
  width: 100%;
  height: 320px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  margin-bottom: 10px;
  overflow: hidden;
}
.ov-chart.net { height: 180px; }
.ov-events h3 {
  margin: 0 0 6px;
  font-size: 0.92rem;
}
.ov-events ul.ev-list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 2px;
  max-height: 240px;
  overflow: auto;
}
.ev-row {
  display: grid;
  grid-template-columns: 96px 54px 110px 1fr;
  gap: 8px;
  align-items: center;
  padding: 4px 8px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 0.85rem;
  border: 1px solid transparent;
}
.ev-row:hover { background: var(--accent-weak); }
.ev-row.active {
  background: var(--warn-weak);
  border-color: var(--warn);
}
.ev-row.buy .ev-type { color: var(--positive); }
.ev-row.sell .ev-type { color: var(--negative); }
.ev-date { color: var(--text-2); font-variant-numeric: tabular-nums; }
.ev-sev {
  display: inline-block;
  text-align: center;
  padding: 1px 8px;
  border-radius: 10px;
  font-size: 0.7rem;
  font-weight: 700;
}
.ev-sev.sev-strong { background: var(--negative); color: #fff; }
.ev-sev.sev-moderate { background: #e08700; color: #fff; }
.ev-sev.sev-normal { background: var(--panel-2); color: var(--text-2); }
.ev-type { font-weight: 600; }
.ev-detail { font-size: 0.8rem; }

.anomaly-summary { margin-left: 8px; font-size: 0.85rem; }
.anomaly-summary .sev {
  margin-left: 6px;
  padding: 1px 8px;
  border-radius: 10px;
  font-size: 0.75rem;
}
.anomaly-summary .sev.strong { background: var(--negative); color: #fff; }
.anomaly-summary .sev.moderate { background: #e08700; color: #fff; }
.anomaly-summary .sev.normal { background: var(--panel-2); color: var(--text-2); }

.ov-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 16px;
  margin: 6px 0 10px;
  padding: 8px 10px;
  background: var(--panel);
  border-radius: var(--radius-sm);
}
.ov-filters .fg { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.ov-filters .fg-label { color: var(--muted); font-size: 0.82rem; margin-right: 4px; }
.ov-filters label.chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 10px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--card);
  font-size: 0.8rem;
  cursor: pointer;
}
.ov-filters label.chip input { margin: 0; }
.ov-filters label.chip .chip-dot {
  width: 8px; height: 8px; border-radius: 50%;
  display: inline-block; background: var(--muted);
}
.ov-filters label.chip .chip-dot.buy { background: var(--positive); }
.ov-filters label.chip .chip-dot.sell { background: var(--negative); }
.ov-filters label.chip .chip-dot.sev-strong { background: var(--negative); }
.ov-filters label.chip .chip-dot.sev-moderate { background: #e08700; }
.ov-filters label.chip .chip-dot.sev-normal { background: var(--muted); }
</style>
