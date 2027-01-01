<template>
  <div class="pattern-rankings">
    <div class="card">
      <div class="page-head">
        <div>
          <h2>技術型態篩選排行</h2>
          <p class="muted subtitle">掃描全市場日／週線型態（已過濾過期與已觸損／已達標型態），以台股 9 年實證權重校準排序。</p>
        </div>
        <div class="page-actions">
          <template v-if="meta">
            <span class="ui-pill muted num">基準日 {{ meta.as_of || "-" }}</span>
            <span v-if="staleState.isStale" class="ui-pill warn num">{{ staleState.label }}</span>
            <span v-else-if="displayDataIsToday" class="ui-pill pos">今日最新</span>
            <span v-else-if="isStaticApiMode || meta.is_trading_day" class="ui-pill warn" :title="`台北今日 ${displayToday}，尚未更新至今日盤後`">盤後待更新</span>
            <span v-if="!isStaticApiMode && meta.rebuilt" class="ui-pill accent">已重算</span>
          </template>
          <button v-if="!isStaticApiMode" :disabled="loading" @click="load({ recompute: true, refreshCache: true })">{{ loading ? "重算中…" : "重算排行" }}</button>
          <button class="secondary" :disabled="loading" @click="load({ recompute: false, refreshCache: true })">重新載入</button>
        </div>
      </div>

      <div class="tools-row">
        <label>模式
          <select v-model="rankMode">
            <option value="pattern">各型態排行</option>
            <option value="weighted">總加權排行</option>
          </select>
        </label>
        <label>週期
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
        <label>最低日均量(張)
          <input type="number" min="0" step="100" v-model.number="minVolume" />
        </label>
        <label v-if="rankMode === 'pattern'" class="toggle-check" title="僅顯示已突破／動能確認、順勢（日線多頭 C>MA20>MA60 / 空頭 C<MA20<MA60）且排除實測負超額之反轉 K 線">
          <input type="checkbox" v-model="onlyConfirmedTrend" />
          <span>只看已確認＋順勢（實證較佳）</span>
        </label>
      </div>

      <p v-if="error" class="error">{{ error }}</p>

      <div v-if="rankMode === 'pattern' && filteredSections.length > 1" class="jump-strip" aria-label="快速跳至型態">
        <span class="jump-label">快速跳轉</span>
        <button
          v-for="s in filteredSections"
          :key="`jump-${sectionKey(s)}`"
          type="button"
          :class="['jump-chip', `dir-${s.direction}`, `tier-${s.empirical_tier || 'conditional'}`]"
          @click="scrollToSection(sectionDomId(s))"
        >
          {{ tfLabel(s.timeframe) }}·{{ s.name_zh }} <b class="num">{{ s.items.length }}</b>
        </button>
      </div>
    </div>

    <details v-if="empiricalScorecard?.items?.length" class="ui-disclosure scorecard-fold">
      <summary>
        台股 9 年型態實測成績單（{{ empiricalScorecard.window || "2018–2026" }}・{{ fmtInt(empiricalScorecard.total_liquid_detections) }} 筆 PIT 對答案）
      </summary>
      <div class="ui-disclosure__body">
        <p class="muted subtitle scorecard-note">
          嚴格 Point-In-Time 回測（{{ empiricalScorecard.window }}，{{ empiricalScorecard.sample_dates }} 個 20 日非重疊樣本日、日成交量 ≥ {{ empiricalScorecard.min_volume_lots }} 張、還原除權息隔日開盤進場至 20 日收盤超額報酬，空方以避跌超額計；權重由訓練期 {{ empiricalScorecard.train_period }} 校準並經樣本外 {{ empiricalScorecard.oos_period }} 驗證）。
        </p>
        <div class="tools-row scorecard-tools">
          <label>週期
            <select v-model="scTfFilter">
              <option value="">日＋週線</option>
              <option value="D">僅日線</option>
              <option value="W">僅週線</option>
            </select>
          </label>
          <label class="toggle-check">
            <input type="checkbox" v-model="scOnlyProven" />
            <span>僅看「台股實證有效」</span>
          </label>
        </div>
        <div class="table-wrap">
          <table class="scorecard-table">
            <thead>
              <tr>
                <th>週期</th>
                <th>方向</th>
                <th>型態</th>
                <th>台股評級</th>
                <th>樣本數</th>
                <th>全樣本 20D 超額</th>
                <th>確認+順勢 20D 超額</th>
                <th>確認+順勢 達標/停損</th>
                <th>實戰解讀</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="row in filteredScorecardRows"
                :key="`${row.timeframe}-${row.direction}-${row.pattern_id}`"
                :class="`sc-row-${row.empirical_tier}`"
              >
                <td>{{ tfLabel(row.timeframe) }}</td>
                <td :class="targetClass(row.direction)">{{ dirLabel(row.direction) }}</td>
                <td><strong>{{ row.name_zh }}</strong></td>
                <td>
                  <span :class="['ui-pill', tierPillClass(row.empirical_tier)]">{{ tierLabel(row.empirical_tier) }}</span>
                </td>
                <td class="num muted">{{ fmtInt(row.sample_n) }}</td>
                <td class="num" :class="signedClass(row.ex20_pct)">{{ signedPctRaw(row.ex20_pct) }}</td>
                <td class="num" :class="signedClass(row.ct_ex20_pct)">
                  <template v-if="row.ct_ex20_pct != null">
                    {{ signedPctRaw(row.ct_ex20_pct) }}
                    <small class="muted">({{ fmtInt(row.ct_n) }})</small>
                  </template>
                  <template v-else>-</template>
                </td>
                <td class="num">
                  <template v-if="row.ct_t20_hit_pct != null && row.ct_s20_hit_pct != null">
                    <span class="positive">{{ pct100(row.ct_t20_hit_pct) }}</span>
                    <span class="muted"> / </span>
                    <span class="negative">{{ pct100(row.ct_s20_hit_pct) }}</span>
                  </template>
                  <template v-else-if="row.t20_hit_pct != null && row.s20_hit_pct != null">
                    <span>{{ pct100(row.t20_hit_pct) }}</span>
                    <span class="muted"> / </span>
                    <span>{{ pct100(row.s20_hit_pct) }}</span>
                  </template>
                  <template v-else>-</template>
                </td>
                <td class="sc-note">{{ row.taiwan_note }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </details>

    <details class="ui-disclosure evidence-fold">
      <summary>相關量價策略參考：布林收斂突破十年回測（非各型態通用勝率）</summary>
      <div class="ui-disclosure__body">
        <StrategyEvidence
          family="boll_squeeze"
          title="相關量價策略參考：布林收斂突破（非本型態排行回測）"
          note="下方型態排行屬當日幾何型態掃描；此處回測證據僅代表獨立的布林收斂突破家族，不代表各型態共享相同勝率。"
        />
      </div>
    </details>

    <details v-if="!isStaticApiMode" class="ui-disclosure backtest-fold">
      <summary>歷史排行一鍵回測工具（含超額報酬與達標／停損命中率）</summary>
      <div class="ui-disclosure__body">
        <p class="muted subtitle">
          隔日開盤進場、持有指定交易日以收盤出場；同步計算相對當日全市場等權重超額報酬（Alpha）與盤中先達標／先停損比率。
        </p>
        <div class="tools-row">
          <label>起始日
            <input type="date" v-model="btStartDate" />
          </label>
          <label>結束日
            <input type="date" v-model="btEndDate" />
          </label>
          <label>持有日
            <input type="number" min="1" max="60" v-model.number="btHoldDays" />
          </label>
          <label>最低分
            <input type="number" min="0" max="1" step="0.05" v-model.number="btMinScore" />
          </label>
          <label>前幾名
            <input type="number" min="1" max="50" v-model.number="btRankLimit" />
          </label>
          <label class="toggle-check">
            <input type="checkbox" v-model="btConfirmedOnly" />
            <span>僅已確認訊號</span>
          </label>
          <label class="toggle-check">
            <input type="checkbox" v-model="btApplyCosts" />
            <span>含交易成本</span>
          </label>
          <label class="toggle-check">
            <input type="checkbox" v-model="btAvoidance" />
            <span>空方以避險計</span>
          </label>
          <button :disabled="btLoading" @click="runBacktest">{{ btLoading ? "回測中…" : "一鍵回測" }}</button>
        </div>
        <p v-if="btError" class="error">{{ btError }}</p>
        <div v-if="btResult" class="bt-summary num">
          <span>Run #<b>{{ btResult.run_id }}</b></span>
          <span>區間 <b>{{ btResult.params.start_date || "不限" }} ～ {{ btResult.params.end_date || "不限" }}</b></span>
          <span>樣本 <b>{{ btResult.summary.trade_count }}</b></span>
          <span>勝率 <b :class="btResult.summary.win_rate >= 0.5 ? 'positive' : 'negative'">{{ pct(btResult.summary.win_rate) }}</b></span>
          <span>平均 <b :class="signedClass(btResult.summary.avg_return_pct)">{{ signedPctRaw(btResult.summary.avg_return_pct) }}</b></span>
          <span v-if="btResult.summary.avg_excess_return_pct != null">超額 <b :class="signedClass(btResult.summary.avg_excess_return_pct)">{{ signedPctRaw(btResult.summary.avg_excess_return_pct) }}</b></span>
          <span v-if="btResult.summary.target_first_rate != null">先達標/停損 <b class="positive">{{ pct(btResult.summary.target_first_rate) }}</b> / <b class="negative">{{ pct(btResult.summary.stop_first_rate) }}</b></span>
          <span>中位 <b :class="signedClass(btResult.summary.median_return_pct)">{{ signedPctRaw(btResult.summary.median_return_pct) }}</b></span>
          <span>MFE <b class="positive">{{ pctRaw(btResult.summary.avg_mfe_pct) }}</b></span>
          <span>MAE <b class="negative">{{ pctRaw(btResult.summary.avg_mae_pct) }}</b></span>
          <span>待確認 <b>{{ btResult.pending_no_future_data }}</b></span>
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
                <th>超額報酬</th>
                <th>先達標 / 停損</th>
                <th>平均 MFE</th>
                <th>平均 MAE</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="g in btResult.groups" :key="`${g.timeframe}-${g.direction}-${g.pattern_id}`">
                <td>{{ tfLabel(g.timeframe) }}</td>
                <td>{{ dirLabel(g.direction) }}</td>
                <td>{{ g.pattern_id }}</td>
                <td class="num">{{ g.trade_count }}</td>
                <td class="num">{{ pct(g.win_rate) }}</td>
                <td class="num" :class="signedClass(g.avg_return_pct)">{{ signedPctRaw(g.avg_return_pct) }}</td>
                <td class="num" :class="signedClass(g.avg_excess_return_pct)">{{ signedPctRaw(g.avg_excess_return_pct) }}</td>
                <td class="num">
                  <template v-if="g.target_first_rate != null && g.stop_first_rate != null">
                    <span class="positive">{{ pct(g.target_first_rate) }}</span> / <span class="negative">{{ pct(g.stop_first_rate) }}</span>
                  </template>
                  <template v-else>-</template>
                </td>
                <td class="num positive">{{ pctRaw(g.avg_mfe_pct) }}</td>
                <td class="num negative">{{ pctRaw(g.avg_mae_pct) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </details>

    <div v-if="loading" class="card"><p class="muted">掃描全市場型態中…</p></div>

    <template v-if="rankMode === 'weighted'">
      <p v-if="filteredWeightedSections.length" class="ui-note weighted-note">
        淨加權分 ＝ 多方總分 − 空方總分（已自動排除台股實測負超額之反轉 K 線與逆勢未突破型態，並依 9 年訓練期實證權重校準）。
      </p>
      <div v-for="s in filteredWeightedSections" :key="`weighted-${s.timeframe}-${s.direction}`" class="card section-card">
        <div class="section-head">
          <h3>
            {{ weightedTfLabel(s.timeframe) }}｜<span :class="s.direction === 'bullish' ? 'positive' : 'negative'">{{ dirLabel(s.direction) }}</span>總加權排行
          </h3>
          <span class="ui-pill muted num">{{ s.items.length }} 檔</span>
        </div>
        <div class="table-wrap">
          <table class="weighted-table">
            <thead>
              <tr>
                <th>#</th>
                <th>標的</th>
                <th>淨加權分</th>
                <th>多 / 空總分</th>
                <th>成交量</th>
                <th>多/空型態數</th>
                <th>主要貢獻型態</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(r, idx) in s.items" :key="`${s.timeframe}-${s.direction}-${r.stock_id}`">
                <td class="num muted">{{ idx + 1 }}</td>
                <td class="stock-cell">
                  <router-link class="stock-link" :to="`/chart?stock_id=${r.stock_id}&tf=${chartTf(s.timeframe)}&auto=1`">
                    <strong class="num">{{ r.stock_id }}</strong> {{ r.name || "-" }}
                  </router-link>
                </td>
                <td class="score num">{{ scoreFmt(r.weighted_score) }}</td>
                <td class="num">
                  <span class="positive">{{ scoreFmt(r.bullish_score) }}</span>
                  <span class="muted"> / </span>
                  <span class="negative">{{ scoreFmt(r.bearish_score) }}</span>
                </td>
                <td class="num">{{ fmtInt(r.volume) }}</td>
                <td class="num">{{ r.bullish_count }} / {{ r.bearish_count }}</td>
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
      <div
        v-for="s in filteredSections"
        :id="sectionDomId(s)"
        :key="sectionKey(s)"
        :class="['card section-card', `section-tier-${s.empirical_tier || 'conditional'}`]"
      >
        <div class="section-head">
          <div class="section-title-group">
            <h3>
              {{ tfLabel(s.timeframe) }}｜<span :class="targetClass(s.direction)">{{ dirLabel(s.direction) }}</span>｜{{ s.name_zh }}
            </h3>
            <span v-if="s.empirical_tier" :class="['ui-pill', tierPillClass(s.empirical_tier)]">
              {{ tierLabel(s.empirical_tier) }}
            </span>
            <span v-if="sectionEmpiricalHint(s)" class="section-emp-hint num">
              {{ sectionEmpiricalHint(s) }}
            </span>
          </div>
          <span class="ui-pill muted num">{{ s.items.length }} 檔</span>
        </div>
        <div class="table-wrap">
          <table class="pattern-table">
            <thead>
              <tr>
                <th>#</th>
                <th>標的</th>
                <th>狀態 / 趨勢</th>
                <th>符合 / 信賴</th>
                <th>型態日</th>
                <th>收盤 / 成交量</th>
                <th>進場</th>
                <th>滿足點</th>
                <th>停損</th>
                <th>量能</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in s.items" :key="`${s.pattern_id}-${r.stock_id}`">
                <td class="num muted">{{ r.rank_no }}</td>
                <td class="stock-cell">
                  <router-link class="stock-link" :to="`/chart?stock_id=${r.stock_id}&tf=${s.timeframe}&auto=1`">
                    <strong class="num">{{ r.stock_id }}</strong> {{ r.name || "-" }}
                  </router-link>
                </td>
                <td class="status-cell">
                  <span v-if="r.confirmed != null || r.signal_status" :class="['ui-pill', statusPillClass(r)]">
                    {{ statusPillLabel(r) }}
                  </span>
                  <span v-if="r.trend_aligned != null" :class="['ui-pill', r.trend_aligned ? 'pos' : 'warn']">
                    {{ r.trend_aligned ? "順勢" : "逆勢" }}
                  </span>
                  <span v-if="r.age_bars != null" class="age-note num">
                    {{ r.age_bars === 0 ? "當日" : `${r.age_bars}根前` }}
                  </span>
                </td>
                <td class="stack-cell num">
                  <strong class="score">{{ pct(r.score) }}</strong>
                  <small>信賴 {{ pct(r.confidence) }}</small>
                </td>
                <td class="num muted">{{ r.last_anchor_date || "-" }}</td>
                <td class="stack-cell num">
                  <strong>{{ fmt(r.close_price) }}</strong>
                  <small>{{ fmtInt(r.volume) }} 張</small>
                </td>
                <td class="num">{{ fmt(r.entry_price) }}</td>
                <td class="num" :class="targetClass(s.direction)">{{ fmt(r.target_price) }}</td>
                <td class="num">{{ fmt(r.stop_loss) }}</td>
                <td class="vol-cell num">
                  <span>{{ r.volume_ratio == null ? "-" : Number(r.volume_ratio).toFixed(2) + "x" }}</span>
                  <span :class="['ui-pill', r.volume_confirmed ? 'pos' : 'muted']">
                    {{ r.volume_confirmed ? "符合" : "未確認" }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
      <div v-if="!loading && meta && !filteredSections.length" class="card empty-filter-card">
        <p class="muted">
          <template v-if="onlyConfirmedTrend && unfilteredSectionCount > 0">
            目前「只看已確認＋順勢」條件下沒有符合標的（另有 {{ unfilteredSectionCount }} 個型態包含醞釀中、逆勢或參考型 K 線）。
          </template>
          <template v-else>
            目前沒有符合篩選條件的型態排行。
          </template>
        </p>
        <button
          v-if="onlyConfirmedTrend && unfilteredSectionCount > 0"
          type="button"
          class="secondary"
          @click="onlyConfirmedTrend = false"
        >
          顯示全部（含醞釀中與逆勢）
        </button>
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed, ref, shallowRef, watch } from "vue";
import { cachedFetch, fetchJson, fetchStaticManifest, invalidatePrefix, isStaticApiMode } from "../stores/apiCache";
import { isScreenerStale } from "../models/chartModel.js";
import { taipeiDate } from "../utils/intradayBoard";
import StrategyEvidence from "../components/StrategyEvidence.vue";

const FILTER_KEY = "patternRankings:filters";
const loading = ref(false);
const error = ref("");
const meta = ref(null);
const manifest = shallowRef(null);
const sections = shallowRef([]);
const weightedRankings = shallowRef([]);
const empiricalScorecard = shallowRef(null);
const rankMode = ref("pattern");
const tfFilter = ref("");
const dirFilter = ref("");
const minVolume = ref(0);
const onlyConfirmedTrend = ref(true);
const scTfFilter = ref("");
const scOnlyProven = ref(false);
const btStartDate = ref("");
const btEndDate = ref("");
const btHoldDays = ref(5);
const btMinScore = ref(0);
const btRankLimit = ref(20);
const btConfirmedOnly = ref(true);
const btApplyCosts = ref(true);
const btAvoidance = ref(true);
const btLoading = ref(false);
const btError = ref("");
const btResult = shallowRef(null);

const displayToday = computed(() => (isStaticApiMode ? taipeiDate() : (meta.value?.today || taipeiDate())));
const displayDataIsToday = computed(() => {
  if (!meta.value?.as_of) return false;
  return isStaticApiMode ? String(meta.value.as_of) === displayToday.value : Boolean(meta.value.data_is_today);
});
const staleState = computed(() => isScreenerStale(meta.value?.as_of, manifest.value));

function tfLabel(tf) {
  return tf === "D" ? "日線" : tf === "W" ? "週線" : tf;
}

function weightedTfLabel(tf) {
  return tf === "ALL" ? "日+週合計" : tfLabel(tf);
}

function dirLabel(d) {
  return { bullish: "多方", bearish: "空方", both: "雙向" }[d] || d;
}

function tierLabel(tier) {
  if (tier === "proven") return "台股實證有效";
  if (tier === "low_edge") return "實測偏弱・僅參考";
  return "需順勢確認";
}

function tierPillClass(tier) {
  if (tier === "proven") return "pos";
  if (tier === "low_edge") return "muted";
  return "warn";
}

function statusPillLabel(r) {
  if (r.signal_status === "confirmed_momentum") return "動能確認";
  if (r.signal_status === "reference_candle") return "K線參考";
  if (r.confirmed === true || r.signal_status === "confirmed_breakout") return "已確認";
  return "醞釀中";
}

function statusPillClass(r) {
  if (r.confirmed === true || r.signal_status === "confirmed_breakout" || r.signal_status === "confirmed_momentum") {
    return "accent";
  }
  return "muted";
}

function sectionEmpiricalHint(s) {
  const st = s?.taiwan_stats;
  if (!st) return "";
  const parts = [];
  if (st.ct_ex20_pct != null) {
    parts.push(`實測確認+順勢 20D超額 ${signedPctRaw(st.ct_ex20_pct)}`);
    if (st.ct_t20_hit_pct != null && st.ct_s20_hit_pct != null) {
      parts.push(`達標/停損 ${pct100(st.ct_t20_hit_pct)}/${pct100(st.ct_s20_hit_pct)}`);
    }
  } else if (st.ex20_pct != null) {
    parts.push(`台股9年全樣本 20D超額 ${signedPctRaw(st.ex20_pct)}`);
  }
  return parts.join(" · ");
}

function sectionKey(s) {
  return `${s.timeframe}:${s.direction}:${s.pattern_id}`;
}

function sectionDomId(s) {
  return `pattern-${s.timeframe}-${s.direction}-${String(s.pattern_id || "").replace(/[^a-zA-Z0-9_-]/g, "_")}`;
}

function scrollToSection(domId) {
  const el = document.getElementById(domId);
  if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
}

function pct(v) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  return Number.isFinite(n) ? `${(n * 100).toFixed(1)}%` : "-";
}

function pct100(v) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  return Number.isFinite(n) ? `${n.toFixed(1)}%` : "-";
}

function pctRaw(v) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  return Number.isFinite(n) ? `${n.toFixed(2)}%` : "-";
}

function signedPctRaw(v) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  if (!Number.isFinite(n)) return "-";
  return `${n > 0 ? "+" : ""}${n.toFixed(2)}%`;
}

function signedClass(v) {
  if (v == null || v === "") return "";
  const n = Number(v);
  if (!Number.isFinite(n) || n === 0) return "";
  return n > 0 ? "positive" : "negative";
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
  return items.map((p) => {
    const flags = [];
    if (p.confirmed === true) flags.push("確認");
    if (p.trend_aligned === true) flags.push("順勢");
    const tag = flags.length ? `[${flags.join("/")}]` : "";
    return `${tfLabel(p.timeframe)} ${p.name_zh || p.pattern_id}${tag}(${scoreFmt(p.score)})`;
  }).join(" / ");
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
    if (typeof obj?.onlyConfirmedTrend === "boolean") onlyConfirmedTrend.value = obj.onlyConfirmedTrend;
  } catch (_) {}
}

function saveFilters() {
  try {
    localStorage.setItem(FILTER_KEY, JSON.stringify({
      rankMode: rankMode.value,
      tfFilter: tfFilter.value,
      dirFilter: dirFilter.value,
      minVolume: minVolume.value || 0,
      onlyConfirmedTrend: onlyConfirmedTrend.value,
    }));
  } catch (_) {}
}

function volumeThresholdForTf(tf) {
  const base = Math.max(0, Number(minVolume.value || 0));
  return tf === "W" ? base * 5 : base;
}

const filteredScorecardRows = computed(() => {
  const rows = empiricalScorecard.value?.items || [];
  return rows.filter((row) => {
    if (scTfFilter.value && row.timeframe !== scTfFilter.value) return false;
    if (scOnlyProven.value && row.empirical_tier !== "proven") return false;
    return true;
  });
});

const baseSectionsByTfDirVol = computed(() => {
  return sections.value.filter((s) => {
    if (tfFilter.value && s.timeframe !== tfFilter.value) return false;
    if (dirFilter.value && s.direction !== dirFilter.value) return false;
    return true;
  }).map((s) => {
    const volGate = volumeThresholdForTf(s.timeframe);
    return {
      ...s,
      items: (s.items || []).filter((row) => Number(row.volume || 0) >= volGate),
    };
  }).filter((s) => s.items.length);
});

const unfilteredSectionCount = computed(() => baseSectionsByTfDirVol.value.length);

const filteredSections = computed(() => {
  return baseSectionsByTfDirVol.value.map((s) => {
    const items = onlyConfirmedTrend.value
      ? s.items.filter((row) => {
        if (row.empirical_tier === "low_edge" || s.empirical_tier === "low_edge") return false;
        if (row.confirmed === false) return false;
        if (row.trend_aligned === false) return false;
        return true;
      })
      : s.items;
    return {
      ...s,
      items: items.slice(0, 20).map((row, index) => ({ ...row, rank_no: index + 1 })),
    };
  }).filter((s) => s.items.length);
});

const filteredWeightedSections = computed(() => {
  return weightedRankings.value.filter((s) => {
    if (tfFilter.value && s.timeframe !== tfFilter.value) return false;
    if (dirFilter.value && s.direction !== dirFilter.value) return false;
    return true;
  }).map((s) => {
    const volGate = volumeThresholdForTf(s.timeframe);
    return {
      ...s,
      items: (s.items || [])
        .filter((row) => Number(row.volume || 0) >= volGate)
        .slice(0, 20),
    };
  }).filter((s) => s.items.length);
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
    const [json, m] = await Promise.all([
      cachedFetch(cacheKey, () => fetchJson(url, { force: refreshCache }), { force: refreshCache }),
      isStaticApiMode ? fetchStaticManifest({ force: refreshCache }) : Promise.resolve(null),
    ]);
    meta.value = {
      as_of: json.as_of,
      today: json.today,
      is_trading_day: json.is_trading_day,
      data_is_today: json.data_is_today,
      rebuilt: json.rebuilt,
    };
    sections.value = json.sections || [];
    weightedRankings.value = json.weighted_rankings || [];
    empiricalScorecard.value = json.empirical_scorecard || null;
    if (m) manifest.value = m;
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
      confirmed_only: btConfirmedOnly.value ? "true" : "false",
      apply_costs: btApplyCosts.value ? "true" : "false",
      avoidance_for_bearish: btAvoidance.value ? "true" : "false",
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

watch([rankMode, tfFilter, dirFilter, minVolume, onlyConfirmedTrend], () => {
  if (rankMode.value === "pattern" && tfFilter.value === "ALL") tfFilter.value = "";
  if (rankMode.value === "weighted" && dirFilter.value === "both") dirFilter.value = "";
  saveFilters();
});

loadSavedFilters();
load({ recompute: false, refreshCache: false });
</script>

<style scoped>
.pattern-rankings { display: flex; flex-direction: column; gap: 0.9rem; }
.pattern-rankings > .card { margin-bottom: 0; }
.subtitle { margin: 0.2rem 0 0; font-size: 0.85rem; }
.tools-row { display: flex; gap: .6rem .85rem; align-items: center; flex-wrap: wrap; margin-top: 0.75rem; }
.tools-row label { color: var(--muted); font-size: 0.84rem; display: inline-flex; align-items: center; gap: .35rem; }
.tools-row input[type="number"],
.tools-row input[type="date"] { width: 96px; }
.tools-row label.toggle-check { color: var(--text-2); cursor: pointer; user-select: none; }
.tools-row label.toggle-check input[type="checkbox"] { width: auto; margin: 0; accent-color: var(--accent); }
.jump-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.4rem;
  margin-top: 0.75rem;
  padding-top: 0.7rem;
  border-top: 1px solid var(--border);
}
.jump-label { color: var(--muted); font-size: 0.78rem; margin-right: 0.2rem; }
.jump-chip {
  display: inline-flex;
  align-items: center;
  gap: 0.3rem;
  padding: 0.24rem 0.65rem;
  border-radius: 999px;
  border: 1px solid var(--border-strong);
  background: var(--panel);
  color: var(--text-2);
  font-size: 0.78rem;
  font-weight: 500;
}
.jump-chip:hover { background: var(--accent-weak); border-color: var(--accent); color: var(--accent); }
.jump-chip.dir-bullish b { color: var(--positive); }
.jump-chip.dir-bearish b { color: var(--negative); }
.jump-chip.tier-low_edge { opacity: 0.75; }
.jump-chip b { font-size: 0.74rem; }
.scorecard-fold, .evidence-fold, .backtest-fold { margin: 0; }
.scorecard-note { line-height: 1.5; margin-bottom: 0.4rem; }
.scorecard-tools { margin-top: 0.35rem; margin-bottom: 0.6rem; }
.scorecard-table { min-width: 920px; }
.scorecard-table .sc-note { max-width: 300px; font-size: 0.78rem; color: var(--text-2); line-height: 1.4; }
.sc-row-low_edge { opacity: 0.78; }
.evidence-fold :deep(.evidence-card) { margin: 0; box-shadow: none; border: none; padding: 0.25rem 0 0; }
.weighted-note { margin: 0; }
.bt-summary { display: flex; flex-wrap: wrap; gap: .65rem 1.2rem; color: var(--muted); font-size: 0.84rem; margin: .75rem 0; }
.bt-summary b { color: var(--text); }
.section-card { overflow: hidden; scroll-margin-top: 72px; }
.section-tier-low_edge { opacity: 0.88; }
.section-head { display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; flex-wrap: wrap; margin-bottom: 0.65rem; }
.section-title-group { display: flex; align-items: center; flex-wrap: wrap; gap: 0.45rem 0.6rem; }
.section-head h3 { margin: 0; font-size: 1rem; }
.section-emp-hint { color: var(--muted); font-size: 0.78rem; }
.table-wrap { overflow-x: auto; max-width: 100%; -webkit-overflow-scrolling: touch; }
.pattern-table { min-width: 920px; }
.weighted-table { min-width: 820px; }
.bt-table { min-width: 900px; }
.stock-cell { white-space: nowrap; }
.status-cell { display: flex; align-items: center; flex-wrap: wrap; gap: 0.25rem; white-space: nowrap; }
.age-note { color: var(--muted); font-size: 0.74rem; }
.stack-cell strong, .stack-cell small { display: block; line-height: 1.4; }
.stack-cell small { color: var(--muted); font-size: 0.76rem; }
.vol-cell { display: flex; align-items: center; gap: 0.4rem; white-space: nowrap; }
.reason { max-width: 460px; font-size: 0.82rem; line-height: 1.45; }
.empty-filter-card { display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; flex-wrap: wrap; }
.empty-filter-card p { margin: 0; }
</style>
