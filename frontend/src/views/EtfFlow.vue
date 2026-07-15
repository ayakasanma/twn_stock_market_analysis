<template>
  <div class="etf-flow">
    <section class="decision-hero">
      <div class="decision-copy">
        <p class="eyebrow">ETF MARKET FIT</p>
        <h1>今天 ETF 怎麼選</h1>
        <p>
          先看盤面，再比較 ETF 成分股的多空、20 日動能與集中風險。
          排名越前代表越貼近目前盤勢，不代表保證獲利。
        </p>
      </div>
      <div class="market-pulse" :class="marketContextTone">
        <span>當下盤面</span>
        <strong>{{ recommendations.market_context?.label || "資料整理中" }}</strong>
        <div>
          <span>市場分數 {{ fmtScore(recommendations.market_context?.score) }}</span>
          <span>偏多股票 {{ fmtPct(recommendations.market_context?.bullish_ratio_pct) }}</span>
        </div>
        <small>盤面 {{ recommendations.as_of || "-" }}｜ETF 持股 {{ recommendations.holdings_latest_date || "-" }}</small>
      </div>
    </section>

    <section class="card recommendation-panel">
      <div class="recommendation-head">
        <div>
          <p class="eyebrow">TODAY'S SHORTLIST</p>
          <h2>今日 ETF 優先順序</h2>
          <p class="muted">先看前三名；若持股揭露落後或策略覆蓋不足，系統會自動降分。</p>
        </div>
        <div class="recommendation-filters">
          <label>
            ETF 類型
            <select v-model="recommendationType">
              <option value="all">全部</option>
              <option value="active">主動式</option>
              <option value="passive">被動式</option>
            </select>
          </label>
          <label>
            主題
            <select v-model="recommendationTheme">
              <option value="all">全部主題</option>
              <option v-for="theme in recommendationThemes" :key="theme" :value="theme">{{ theme }}</option>
            </select>
          </label>
        </div>
      </div>

      <p v-if="loading && !recommendations.items?.length" class="muted">正在計算 ETF 盤面匹配度…</p>
      <div v-else-if="topRecommendations.length" class="recommendation-grid">
        <article
          v-for="item in topRecommendations"
          :key="item.etf_id"
          class="recommendation-card"
          :class="actionClass(item.action)"
          @click="showDiff(item.etf_id)"
        >
          <div class="rank-line">
            <span class="rank-number">#{{ item.rank }}</span>
            <span class="action-pill" :class="actionClass(item.action)">{{ item.action }}</span>
          </div>
          <div class="etf-title-line">
            <div>
              <strong>{{ item.etf_id }}</strong>
              <h3>{{ item.name }}</h3>
            </div>
            <div class="fit-score">
              <strong>{{ item.score }}</strong>
              <span>匹配分</span>
            </div>
          </div>
          <div class="theme-line">
            <span class="theme-pill">{{ item.theme }}</span>
            <span>{{ item.is_active ? "主動式" : "被動式" }}</span>
            <span>{{ freshnessLabel(item.freshness) }}</span>
          </div>
          <div class="score-track" aria-hidden="true">
            <span :style="{ width: `${Math.max(0, Math.min(100, item.score || 0))}%` }"></span>
          </div>
          <div class="signal-metrics">
            <div><span>成分股偏多</span><strong>{{ fmtPct(item.bullish_weight_pct) }}</strong></div>
            <div><span>20 日動能</span><strong :class="metricClass(item.weighted_return_20d_pct)">{{ signedPct(item.weighted_return_20d_pct) }}</strong></div>
            <div><span>前十大集中</span><strong>{{ fmtPct(item.top10_weight_pct) }}</strong></div>
          </div>
          <p class="decision-reason">{{ item.reasons?.[0] }}；{{ item.reasons?.[1] }}</p>
          <div class="holding-chips">
            <span v-for="holding in item.top_holdings?.slice(0, 3)" :key="holding.stock_id">
              {{ holding.stock_name }} {{ fmtPct(holding.weight_pct) }}
            </span>
          </div>
          <p v-if="item.risk_flags?.length" class="risk-note">注意：{{ item.risk_flags.join("、") }}</p>
        </article>
      </div>
      <p v-else class="muted">目前篩選條件沒有可比較的 ETF。</p>

      <div v-if="filteredRecommendations.length" class="ranking-table-wrap">
        <table class="ranking-table">
          <thead>
            <tr><th>順位</th><th>ETF</th><th>主題</th><th>建議</th><th>匹配分</th><th>20 日動能</th><th>偏多權重</th><th>資料</th></tr>
          </thead>
          <tbody>
            <tr v-for="item in filteredRecommendations.slice(0, 12)" :key="`rank-${item.etf_id}`" @click="showDiff(item.etf_id)">
              <td>#{{ item.rank }}</td>
              <td><strong>{{ item.etf_id }}</strong><span>{{ item.name }}</span></td>
              <td>{{ item.theme }}</td>
              <td><span class="action-pill" :class="actionClass(item.action)">{{ item.action }}</span></td>
              <td><strong>{{ item.score }}</strong></td>
              <td :class="metricClass(item.weighted_return_20d_pct)">{{ signedPct(item.weighted_return_20d_pct) }}</td>
              <td>{{ fmtPct(item.bullish_weight_pct) }}</td>
              <td>{{ freshnessLabel(item.freshness) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p class="method-note">{{ recommendations.methodology }}</p>
      <p class="method-note">{{ recommendations.disclaimer }}</p>
    </section>

    <div class="card">
      <h2>ETF 每日持股進出</h2>
      <p class="muted">
        持股淨買賣＝該 ETF 當日增減持股估值（Σ 增減張數 × 當日收盤價，反映操作/換股）。
        主動式 ETF 每日揭露全部持股；被動 ETF 追蹤規模前 30 大。
      </p>
      <div class="toolbar">
        <button v-if="!isStaticApiMode" :disabled="loadingJob" @click="loadHoldings">
          {{ loadingJob ? jobMessage || "抓取中…" : "抓取最新持股快照" }}
        </button>
        <button :disabled="loading" class="secondary" @click="fetchAll(true)">重新整理</button>
        <span v-if="jobError" class="error">{{ jobError }}</span>
      </div>
      <p v-if="error" class="error">{{ error }}</p>
      <p v-if="status.needs_load && !loadingJob" class="muted">
        資料庫尚無 ETF 持股快照，正在自動初始化…若久未出現請點「抓取最新持股快照」。
      </p>
      <p v-else-if="status.latest_date && !status.can_compare" class="muted">
        目前僅有 {{ status.snapshot_days }} 個快照日，正在回補歷史以計算每日加減倉…
      </p>
      <p v-else-if="status.can_compare" class="muted">
        已可計算每日加減倉（{{ status.snapshot_days }} 個快照日，最新 {{ status.latest_date }}）。
      </p>
    </div>

    <!-- 每日加減倉明細 -->
    <div class="card">
      <h2>每日 ETF 加減倉明細</h2>
      <p class="muted">各 ETF 相對前一快照日的持股增減（股數 × 收盤價估值）。</p>
      <div class="toolbar">
        <button v-if="!isStaticApiMode" :disabled="loadingHistory" class="secondary" @click="ensureHistory">
          {{ loadingHistory ? "回補中…" : "回補歷史快照" }}
        </button>
        <button :disabled="loading" class="secondary" @click="fetchDailyChanges(true)">重新整理</button>
        <span v-if="dailyChanges.as_of" class="muted">
          {{ dailyChanges.prev_date }} → {{ dailyChanges.as_of }}，共 {{ dailyChanges.count }} 筆異動
        </span>
      </div>
      <p v-if="dailyChanges.message" class="muted">{{ dailyChanges.message }}</p>
      <table v-else-if="dailyChanges.items && dailyChanges.items.length">
        <thead>
          <tr>
            <th>ETF</th><th>代碼</th><th>名稱</th><th>狀態</th>
            <th>增減股數</th><th>估值(元)</th><th>權重%</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in dailyChanges.items" :key="r.etf_id + '-' + r.stock_id">
            <td>
              <a href="#" class="stock-link" @click.prevent="showDiff(r.etf_id)">{{ r.etf_id }}</a>
            </td>
            <td>{{ r.stock_id }}</td>
            <td>
              <router-link :to="chartLink(r.stock_id)" class="stock-link">{{ r.stock_name }}</router-link>
            </td>
            <td><span :class="statusClass(r.status)">{{ statusLabel(r.status) }}</span></td>
            <td :class="r.change_shares > 0 ? 'positive' : (r.change_shares < 0 ? 'negative' : '')">
              {{ fmtShares(r.change_shares) }}
            </td>
            <td :class="r.change_value > 0 ? 'positive' : (r.change_value < 0 ? 'negative' : '')">
              {{ fmtValue(r.change_value) }}
            </td>
            <td>{{ r.cur_weight_pct ?? "-" }}</td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- 個股買賣超排行 -->
    <div class="card">
      <h2>個股買賣超排行（跨 ETF 合計）</h2>
      <div class="toolbar">
        <label>
          回看：
          <select v-model.number="rankDays" @change="fetchRanking(true)">
            <option :value="1">當日</option>
            <option :value="5">5 日</option>
            <option :value="20">20 日</option>
            <option :value="60">60 日</option>
          </select>
        </label>
        <label>
          <input type="checkbox" v-model="onlyActive" @change="fetchRanking(true)" />
          只看主動式 ETF
        </label>
        <span v-if="ranking.as_of" class="muted">基準日：{{ ranking.as_of }}</span>
      </div>
      <p v-if="ranking.message" class="muted">{{ ranking.message }}</p>
      <div v-else class="two-col">
        <div>
          <h3 class="positive">🔴 買超</h3>
          <table>
            <thead>
              <tr><th>代碼</th><th>名稱</th><th>估值(元)</th><th>張數</th><th>ETF 檔數</th></tr>
            </thead>
            <tbody>
              <tr v-for="r in ranking.buys" :key="'b' + r.stock_id">
                <td>{{ r.stock_id }}</td>
                <td><router-link :to="chartLink(r.stock_id)" class="stock-link">{{ r.stock_name }}</router-link></td>
                <td class="positive">{{ fmtValue(r.total_value) }}</td>
                <td>{{ fmtShares(r.total_change_shares) }}</td>
                <td>{{ r.etf_count }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div>
          <h3 class="negative">🟢 賣超</h3>
          <table>
            <thead>
              <tr><th>代碼</th><th>名稱</th><th>估值(元)</th><th>張數</th><th>ETF 檔數</th></tr>
            </thead>
            <tbody>
              <tr v-for="r in ranking.sells" :key="'s' + r.stock_id">
                <td>{{ r.stock_id }}</td>
                <td><router-link :to="chartLink(r.stock_id)" class="stock-link">{{ r.stock_name }}</router-link></td>
                <td class="negative">{{ fmtValue(r.total_value) }}</td>
                <td>{{ fmtShares(r.total_change_shares) }}</td>
                <td>{{ r.etf_count }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- 個股反查 -->
    <div class="card">
      <h2>用個股反查 ETF</h2>
      <div class="toolbar">
        <StockSearch v-model="lookupInput" placeholder="輸入股票代號或名稱" @submit="lookupStock(lookupInput)" />
        <button @click="lookupStock(lookupInput)">查詢</button>
      </div>
      <div v-if="lookup && lookup.stock_id">
        <p class="muted">{{ lookup.stock_id }} 被 {{ lookup.holder_count }} 檔 ETF 持有</p>
        <table v-if="lookup.items?.length">
          <thead>
            <tr><th>ETF</th><th>名稱</th><th>類型</th><th>持股日</th><th>權重%</th><th>持有股數</th><th>最近增減</th></tr>
          </thead>
          <tbody>
            <tr v-for="r in lookup.items" :key="r.etf_id">
              <td>{{ r.etf_id }}</td>
              <td><a href="#" class="stock-link" @click.prevent="showDiff(r.etf_id)">{{ r.etf_name }}</a></td>
              <td>{{ r.is_active ? "主動" : "被動" }}</td>
              <td>{{ r.as_of }}</td>
              <td>{{ r.weight_pct }}</td>
              <td>{{ fmtShares(r.shares, true) }}</td>
              <td :class="r.change_shares > 0 ? 'positive' : (r.change_shares < 0 ? 'negative' : '')">
                {{ r.change_shares != null ? fmtShares(r.change_shares) : "-" }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- ETF 卡片列表 -->
    <div class="card">
      <h2>ETF 卡片列表</h2>
      <div class="toolbar">
        <label>
          <select v-model="cardFilter" @change="fetchOverview(true)">
            <option value="">全部</option>
            <option value="active">主動式</option>
            <option value="passive">被動式</option>
          </select>
        </label>
      </div>
      <p v-if="loading && !overview.length" class="muted">載入 ETF 卡片中…</p>
      <p v-else-if="!overview.length && !loading" class="muted">
        尚無 ETF 持股資料。
        <button class="inline-btn" :disabled="loadingJob" @click="quickLoad">立即抓取（同步 10 檔）</button>
        或點上方「抓取最新持股快照」載入全部。
      </p>
      <div class="cards">
        <div v-for="e in overview" :key="e.etf_id" class="etf-card" @click="showDiff(e.etf_id)">
          <div class="etf-card-head">
            <strong>{{ e.etf_id }} {{ e.name }}</strong>
            <span class="tag" :class="e.is_active ? 'tag-active' : 'tag-passive'">
              {{ e.is_active ? "主動" : "被動" }}
            </span>
          </div>
          <p class="muted small">持股日：{{ e.as_of }}｜持股 {{ e.holdings_count }} 檔｜異動 {{ e.changed_count }} 筆</p>
          <template v-if="e.is_baseline">
            <p class="muted small">首日快照 — 重倉股（隔日可算進出）</p>
            <div class="small">
              <span v-for="t in e.top_holdings" :key="'th' + t.stock_id" class="chip chip-hold">
                {{ t.stock_name }} {{ t.weight_pct }}%
              </span>
            </div>
          </template>
          <template v-else>
            <p :class="e.net_buy_value > 0 ? 'positive' : (e.net_buy_value < 0 ? 'negative' : 'muted')">
              持股淨買賣：{{ fmtValue(e.net_buy_value) }}
            </p>
            <div class="small">
              <span v-for="t in e.top_buys" :key="'tb' + t.stock_id" class="chip chip-buy">
                {{ t.stock_name }} +{{ fmtValue(t.value) }}
              </span>
              <span v-for="t in e.top_sells" :key="'ts' + t.stock_id" class="chip chip-sell">
                {{ t.stock_name }} {{ fmtValue(t.value) }}
              </span>
            </div>
          </template>
        </div>
      </div>
    </div>

    <!-- 單一 ETF 持股增減明細 -->
    <div v-if="diff && diff.etf_id" class="card">
      <h2>{{ diff.etf_id }} 持股增減明細</h2>
      <p class="muted">
        快照日：{{ diff.as_of }}（vs {{ diff.prev_date || "無前一快照" }}）｜
        <template v-if="diff.is_baseline">首日快照，以下為重倉股清單</template>
        <template v-else>
          淨買賣估值：<span :class="diff.net_buy_value > 0 ? 'positive' : 'negative'">{{ fmtValue(diff.net_buy_value) }}</span>
        </template>
      </p>
      <table>
        <thead>
          <tr>
            <th>代碼</th><th>名稱</th><th>狀態</th><th>前次股數</th><th>目前股數</th>
            <th>增減股數</th><th>估值(元)</th><th>權重%</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in diffItemsShown" :key="r.stock_id">
            <td>{{ r.stock_id }}</td>
            <td><router-link :to="chartLink(r.stock_id)" class="stock-link">{{ r.stock_name }}</router-link></td>
            <td>
              <span :class="statusClass(r.status)">{{ statusLabel(r.status) }}</span>
            </td>
            <td>{{ fmtShares(r.prev_shares, true) }}</td>
            <td>{{ fmtShares(r.cur_shares, true) }}</td>
            <td :class="r.change_shares > 0 ? 'positive' : (r.change_shares < 0 ? 'negative' : '')">
              {{ fmtShares(r.change_shares) }}
            </td>
            <td :class="r.change_value > 0 ? 'positive' : (r.change_value < 0 ? 'negative' : '')">
              {{ fmtValue(r.change_value) }}
            </td>
            <td>{{ r.cur_weight_pct ?? "-" }}</td>
          </tr>
        </tbody>
      </table>
      <label class="muted small">
        <input type="checkbox" v-model="showUnchanged" /> 顯示未異動持股
      </label>
    </div>

    <!-- ETF 重倉股排行 -->
    <div class="card">
      <h2>📊 ETF 重倉股排行（被最多 ETF 持有）</h2>
      <table v-if="topHoldings.items && topHoldings.items.length">
        <thead>
          <tr><th>#</th><th>代碼</th><th>名稱</th><th>ETF 檔數</th><th>合計權重%</th><th>平均權重%</th></tr>
        </thead>
        <tbody>
          <tr v-for="(r, i) in topHoldings.items" :key="r.stock_id">
            <td>{{ i + 1 }}</td>
            <td>{{ r.stock_id }}</td>
            <td><router-link :to="chartLink(r.stock_id)" class="stock-link">{{ r.stock_name }}</router-link></td>
            <td>{{ r.etf_count }}</td>
            <td>{{ r.total_weight_pct }}</td>
            <td>{{ r.avg_weight_pct }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else class="muted">尚無資料。</p>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from "vue";
import { cachedFetch, fetchJson, invalidatePrefix, isStaticApiMode } from "../stores/apiCache";
import StockSearch from "../components/StockSearch.vue";

const loading = ref(false);
const error = ref("");
const loadingJob = ref(false);
const jobMessage = ref("");
const jobError = ref("");

const overview = ref([]);
const recommendations = ref({ items: [], market_context: {} });
const recommendationType = ref("all");
const recommendationTheme = ref("all");
const cardFilter = ref("");
const ranking = ref({});
const rankDays = ref(1);
const onlyActive = ref(true);
const topHoldings = ref({});
const lookup = ref(null);
const lookupInput = ref("");
const diff = ref(null);
const showUnchanged = ref(false);
const status = ref({ needs_load: false, can_compare: false });
const dailyChanges = ref({});
const loadingHistory = ref(false);

const filteredRecommendations = computed(() => {
  return (recommendations.value.items || []).filter((item) => {
    const typeOk = recommendationType.value === "all"
      || (recommendationType.value === "active" && item.is_active)
      || (recommendationType.value === "passive" && !item.is_active);
    const themeOk = recommendationTheme.value === "all" || item.theme === recommendationTheme.value;
    return typeOk && themeOk;
  });
});

const topRecommendations = computed(() => filteredRecommendations.value.slice(0, 3));
const recommendationThemes = computed(() => {
  return [...new Set((recommendations.value.items || []).map((item) => item.theme).filter(Boolean))].sort();
});
const marketContextTone = computed(() => {
  const score = Number(recommendations.value.market_context?.score);
  if (!Number.isFinite(score)) return "neutral";
  if (score >= 12) return "bullish";
  if (score <= -12) return "bearish";
  return "neutral";
});

const diffItemsShown = computed(() => {
  if (!diff.value?.items) return [];
  if (diff.value.is_baseline) return diff.value.items;
  return showUnchanged.value
    ? diff.value.items
    : diff.value.items.filter((x) => x.status !== "unchanged");
});

function fmtValue(v) {
  if (v == null) return "-";
  const abs = Math.abs(v);
  const sign = v > 0 ? "+" : v < 0 ? "-" : "";
  if (abs >= 1e8) return `${sign}${(abs / 1e8).toFixed(2)} 億`;
  if (abs >= 1e4) return `${sign}${(abs / 1e4).toFixed(1)} 萬`;
  return `${sign}${abs.toLocaleString()}`;
}

function fmtShares(v, plain = false) {
  if (v == null) return "-";
  const lots = v / 1000;
  const sign = !plain && lots > 0 ? "+" : "";
  return `${sign}${lots.toLocaleString(undefined, { maximumFractionDigits: 1 })} 張`;
}

function fmtPct(value) {
  const number = Number(value);
  return Number.isFinite(number) ? `${number.toFixed(1)}%` : "-";
}

function signedPct(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "-";
  return `${number > 0 ? "+" : ""}${number.toFixed(1)}%`;
}

function fmtScore(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "-";
  return `${number > 0 ? "+" : ""}${number.toFixed(1)}`;
}

function metricClass(value) {
  const number = Number(value);
  if (!Number.isFinite(number) || number === 0) return "";
  return number > 0 ? "positive" : "negative";
}

function actionClass(action) {
  return {
    "優先布局": "action-priority",
    "分批觀察": "action-watch",
    "中性配置": "action-neutral",
    "暫緩": "action-hold",
    "資料待補": "action-data",
  }[action] || "action-neutral";
}

function freshnessLabel(value) {
  return { current: "當日持股", recent: "近期持股", stale: "持股待更新" }[value] || "日期未知";
}

function statusLabel(s) {
  return { added: "新建倉", removed: "清倉", increased: "加碼", decreased: "減碼", unchanged: "持平", baseline: "首日快照" }[s] || s;
}

function statusClass(s) {
  if (s === "added" || s === "increased") return "positive";
  if (s === "removed" || s === "decreased") return "negative";
  return "muted";
}

function chartLink(stockId) {
  return `/chart?stock_id=${encodeURIComponent(stockId)}`;
}

async function fetchStatus() {
  try {
    status.value = await fetchJson("/api/etf/status");
  } catch {
    status.value = { needs_load: true, can_compare: false };
  }
}

async function fetchOverview(force = false) {
  const q = cardFilter.value === "active" ? "?only_active=true" : cardFilter.value === "passive" ? "?only_active=false" : "";
  const data = await cachedFetch(`etf/overview${q}`, () => fetchJson(`/api/etf/overview${q}`), { force });
  overview.value = data.items || [];
}

async function fetchRecommendations(force = false) {
  recommendations.value = await cachedFetch(
    "etf/recommendations",
    () => fetchJson("/api/etf/recommendations"),
    { force }
  );
}

async function fetchRanking(force = false) {
  const q = `?days=${rankDays.value}&only_active=${onlyActive.value}`;
  ranking.value = await cachedFetch(`etf/flow-ranking${q}`, () => fetchJson(`/api/etf/flow-ranking${q}`), { force });
}

async function fetchTopHoldings(force = false) {
  topHoldings.value = await cachedFetch("etf/top-holdings", () => fetchJson("/api/etf/top-holdings"), { force });
}

async function fetchDailyChanges(force = false) {
  const q = `?only_active=${onlyActive.value}`;
  dailyChanges.value = await cachedFetch(
    `etf/daily-changes${q}`,
    () => fetchJson(`/api/etf/daily-changes${q}`),
    { force }
  );
}

async function ensureHistory() {
  loadingHistory.value = true;
  try {
    await fetchJson("/api/etf/ensure-history", { method: "POST" });
    await fetchStatus();
    invalidatePrefix("etf/");
    await fetchAll(true);
    await fetchDailyChanges(true);
  } catch (e) {
    error.value = e.message || "回補失敗";
  } finally {
    loadingHistory.value = false;
  }
}

async function fetchAll(force = false) {
  loading.value = true;
  error.value = "";
  try {
    if (force) invalidatePrefix("etf/");
    await Promise.all([
      fetchRecommendations(force),
      fetchOverview(force),
      fetchRanking(force),
      fetchTopHoldings(force),
      fetchDailyChanges(force),
    ]);
  } catch (e) {
    error.value = e.message || "載入失敗";
  } finally {
    loading.value = false;
  }
}

async function lookupStock(sid) {
  const id = String(sid || "").trim();
  if (!id) return;
  lookupInput.value = id;
  try {
    const payload = await fetchJson(`/api/stocks/${encodeURIComponent(id)}/analysis`);
    lookup.value = payload?.etf || { stock_id: id, holder_count: 0, items: [] };
  } catch (e) {
    error.value = e.message || "查詢失敗";
  }
}

async function showDiff(etfId) {
  try {
    diff.value = await fetchJson(`/api/etf/${etfId}/diff`);
  } catch (e) {
    error.value = e.message || "查詢失敗";
  }
}

async function quickLoad() {
  loadingJob.value = true;
  jobError.value = "";
  try {
    await fetchJson("/api/etf/load-holdings-sync?limit=10", { method: "POST" });
    await fetchStatus();
    await fetchAll(true);
  } catch (e) {
    jobError.value = e.message || "快速載入失敗";
  } finally {
    loadingJob.value = false;
  }
}

async function loadHoldings() {
  loadingJob.value = true;
  jobError.value = "";
  jobMessage.value = "啟動中…";
  try {
    const { job_id } = await fetchJson("/api/etf/load-holdings", { method: "POST" });
    // 輪詢 job 進度
    for (;;) {
      await new Promise((r) => setTimeout(r, 2500));
      const job = await fetchJson(`/api/jobs/${job_id}`);
      jobMessage.value = job.message || "";
      if (job.status === "completed") {
        jobMessage.value = "";
        await fetchStatus();
        await fetchAll(true);
        break;
      }
      if (job.status === "failed") {
        jobError.value = job.error || "抓取失敗";
        break;
      }
    }
  } catch (e) {
    jobError.value = e.message || "抓取失敗";
  } finally {
    loadingJob.value = false;
  }
}

onMounted(async () => {
  await fetchStatus();
  if (isStaticApiMode) {
    await fetchAll(false);
    return;
  }
  if (!status.value.can_compare) {
    await ensureHistory();
  } else {
    await fetchAll(false);
    if (status.value.needs_load && !overview.value.length) {
      await quickLoad();
    }
  }
});
</script>

<style scoped>
.decision-hero {
  display: grid;
  grid-template-columns: minmax(0, 1.5fr) minmax(280px, 0.7fr);
  gap: 1rem;
  margin-bottom: 1rem;
  padding: clamp(1.2rem, 3vw, 2rem);
  border: 1px solid color-mix(in srgb, var(--accent) 32%, var(--border));
  border-radius: var(--radius);
  background:
    radial-gradient(circle at 12% 15%, color-mix(in srgb, var(--accent) 16%, transparent), transparent 42%),
    linear-gradient(135deg, var(--panel), var(--panel-2));
  box-shadow: var(--shadow);
}
.decision-copy h1 { margin: 0.2rem 0 0.55rem; font-size: clamp(1.65rem, 4vw, 2.55rem); letter-spacing: -0.04em; }
.decision-copy p:last-child { max-width: 680px; margin: 0; color: var(--muted); line-height: 1.7; }
.eyebrow { margin: 0; color: var(--accent); font-size: 0.7rem; font-weight: 800; letter-spacing: 0.16em; }
.market-pulse { align-self: stretch; display: flex; flex-direction: column; justify-content: center; gap: 0.45rem; padding: 1rem 1.15rem; border-radius: var(--radius-sm); border: 1px solid var(--border); background: color-mix(in srgb, var(--panel) 78%, transparent); }
.market-pulse > span { color: var(--muted); font-size: 0.75rem; }
.market-pulse > strong { font-size: 1.55rem; }
.market-pulse > div { display: flex; gap: 0.8rem; flex-wrap: wrap; font-size: 0.78rem; }
.market-pulse small { color: var(--muted); }
.market-pulse.bullish { border-color: color-mix(in srgb, var(--positive) 46%, var(--border)); }
.market-pulse.bearish { border-color: color-mix(in srgb, var(--negative) 46%, var(--border)); }
.recommendation-panel { overflow: hidden; }
.recommendation-head { display: flex; justify-content: space-between; gap: 1rem; align-items: flex-start; margin-bottom: 1rem; }
.recommendation-head h2 { margin: 0.15rem 0; }
.recommendation-filters { display: flex; gap: 0.65rem; flex-wrap: wrap; }
.recommendation-filters label { display: grid; gap: 0.3rem; color: var(--muted); font-size: 0.72rem; }
.recommendation-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.85rem; }
.recommendation-card { min-width: 0; padding: 1rem; border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--panel-2); cursor: pointer; transition: transform 0.15s, border-color 0.15s, box-shadow 0.15s; }
.recommendation-card:hover { transform: translateY(-2px); border-color: var(--accent); box-shadow: var(--shadow); }
.recommendation-card.action-priority { border-top: 3px solid var(--positive); }
.recommendation-card.action-watch { border-top: 3px solid var(--accent); }
.recommendation-card.action-hold { border-top: 3px solid var(--negative); }
.rank-line, .etf-title-line, .theme-line { display: flex; align-items: center; justify-content: space-between; gap: 0.55rem; }
.rank-number { color: var(--muted); font-size: 0.75rem; font-weight: 800; }
.action-pill { display: inline-flex; align-items: center; white-space: nowrap; padding: 0.2rem 0.58rem; border-radius: 999px; font-size: 0.7rem; font-weight: 800; }
.action-pill.action-priority { color: var(--positive); background: var(--positive-weak); }
.action-pill.action-watch { color: var(--accent); background: var(--accent-weak); }
.action-pill.action-neutral, .action-pill.action-data { color: var(--muted); background: var(--panel-3); }
.action-pill.action-hold { color: var(--negative); background: var(--negative-weak); }
.etf-title-line { margin-top: 0.8rem; align-items: flex-start; }
.etf-title-line > div:first-child { min-width: 0; }
.etf-title-line > div:first-child > strong { color: var(--accent); font-size: 0.78rem; }
.etf-title-line h3 { margin: 0.18rem 0 0; overflow-wrap: anywhere; font-size: 1.02rem; }
.fit-score { flex: 0 0 auto; text-align: right; }
.fit-score strong { display: block; font-size: 1.65rem; line-height: 1; }
.fit-score span { color: var(--muted); font-size: 0.65rem; }
.theme-line { justify-content: flex-start; flex-wrap: wrap; margin-top: 0.65rem; color: var(--muted); font-size: 0.68rem; }
.theme-pill { color: var(--accent); background: var(--accent-weak); padding: 0.16rem 0.5rem; border-radius: 999px; font-weight: 700; }
.score-track { height: 5px; margin: 0.72rem 0; overflow: hidden; border-radius: 99px; background: var(--panel-3); }
.score-track span { display: block; height: 100%; border-radius: inherit; background: linear-gradient(90deg, var(--accent), var(--positive)); }
.signal-metrics { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
.signal-metrics div { min-width: 0; padding: 0.48rem; border-right: 1px solid var(--border); }
.signal-metrics div:last-child { border-right: 0; }
.signal-metrics span, .signal-metrics strong { display: block; }
.signal-metrics span { color: var(--muted); font-size: 0.61rem; }
.signal-metrics strong { margin-top: 0.12rem; font-size: 0.78rem; }
.decision-reason { min-height: 2.6em; margin: 0.7rem 0 0.45rem; font-size: 0.72rem; line-height: 1.45; }
.holding-chips { display: flex; flex-wrap: wrap; gap: 0.3rem; }
.holding-chips span { padding: 0.15rem 0.4rem; border-radius: 6px; background: var(--panel-3); color: var(--muted); font-size: 0.65rem; }
.risk-note { margin: 0.55rem 0 0; color: var(--negative); font-size: 0.66rem; }
.ranking-table-wrap { margin-top: 1rem; overflow-x: auto; }
.ranking-table tbody tr { cursor: pointer; }
.ranking-table td:nth-child(2) span { display: block; max-width: 180px; color: var(--muted); font-size: 0.68rem; }
.method-note { margin: 0.7rem 0 0; color: var(--muted); font-size: 0.68rem; line-height: 1.5; }
.toolbar { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; margin-bottom: 0.75rem; }
.two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; }
@media (max-width: 1050px) {
  .recommendation-grid { grid-template-columns: 1fr 1fr; }
  .recommendation-card:nth-child(3) { grid-column: 1 / -1; }
}
@media (max-width: 900px) {
  .decision-hero, .two-col { grid-template-columns: 1fr; }
  .recommendation-head { flex-direction: column; }
}
@media (max-width: 650px) {
  .recommendation-grid { grid-template-columns: 1fr; }
  .recommendation-card:nth-child(3) { grid-column: auto; }
  .recommendation-filters { width: 100%; }
  .recommendation-filters label { flex: 1; }
  .recommendation-filters select { width: 100%; }
  .signal-metrics { grid-template-columns: 1fr; }
  .signal-metrics div { border-right: 0; border-bottom: 1px solid var(--border); }
  .signal-metrics div:last-child { border-bottom: 0; }
}
.cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 0.75rem; }
.etf-card {
  background: var(--panel);
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  padding: 0.85rem;
  cursor: pointer;
  transition: border-color 0.15s, transform 0.12s, box-shadow 0.15s;
}
.etf-card:hover { border-color: var(--accent); transform: translateY(-1px); box-shadow: var(--shadow); }
.etf-card-head { display: flex; justify-content: space-between; align-items: center; }
.tag { font-size: 0.72rem; padding: 0.12rem 0.55rem; border-radius: 999px; font-weight: 600; }
.tag-active { background: var(--accent-weak); color: var(--accent); }
.tag-passive { background: var(--panel-2); color: var(--muted); }
.chip { display: inline-block; font-size: 0.75rem; padding: 0.1rem 0.5rem; margin: 0.15rem 0.2rem 0 0; border-radius: 999px; font-weight: 500; }
.chip-buy { background: var(--positive-weak); color: var(--positive); }
.chip-sell { background: var(--negative-weak); color: var(--negative); }
.chip-hold { background: var(--accent-weak); color: var(--accent); }
.inline-btn {
  background: var(--panel-2); border: none; color: var(--accent);
  padding: 0.2rem 0.65rem; border-radius: 999px; cursor: pointer; font-size: 0.85rem; margin-left: 0.25rem;
}
.inline-btn:hover { background: var(--panel-3); }
.small { font-size: 0.82rem; }
h3 { margin: 0.25rem 0 0.5rem; font-size: 1rem; }
</style>
