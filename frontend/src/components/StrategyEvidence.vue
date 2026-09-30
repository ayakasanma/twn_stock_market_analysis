<template>
  <section class="card evidence-card" :aria-busy="loading">
    <div class="evidence-head">
      <div>
        <p class="eyebrow">WALK-FORWARD EVIDENCE</p>
        <h2>{{ title || `${familyLabel(family)}回測證據` }}</h2>
      </div>
      <router-link :to="{ path: '/strategies', query: { family } }">開啟策略實驗室</router-link>
    </div>

    <p v-if="loading" class="muted">讀取最長十年回測與時間切分驗證…</p>
    <p v-else-if="error" class="evidence-warning">回測證據暫時無法讀取：{{ error }}</p>
    <p v-else-if="payload?.status !== 'ready'" class="evidence-warning">
      回測尚未達可用狀態（{{ payload?.reason || payload?.status || "無資料" }}），本頁篩選結果不可視為已驗證勝率。
    </p>
    <template v-else>
      <div class="evidence-grid">
        <div>
          <span>{{ isAvoid ? "時間切分避跌效益" : "時間切分淨平均" }}</span>
          <strong :class="metricTone(walkMetrics?.avg_return_pct)">{{ pct(walkMetrics?.avg_return_pct) }}</strong>
          <small>{{ isAvoid ? "空手避免後續跌幅，不是假設放空" : "已扣交易成本，walk-forward" }}</small>
        </div>
        <div>
          <span>時間切分勝率</span>
          <strong>{{ pct(walkMetrics?.win_rate_pct) }}</strong>
          <small>95% 區間 {{ interval(walkMetrics?.win_rate_ci95) }}</small>
        </div>
        <div>
          <span>樣本 / 獲利因子</span>
          <strong>{{ integer(walkMetrics?.sample_count) }} / {{ profitFactor(walkMetrics) }}</strong>
          <small>{{ statusLabel(walkMetrics?.status) }} · 穩定度 {{ walkMetrics?.stability_grade || "-" }}</small>
        </div>
        <div>
          <span>時間切分最大回落</span>
          <strong :class="metricTone(walkMetrics?.max_drawdown_pct)">{{ pct(walkMetrics?.max_drawdown_pct) }}</strong>
          <small>等權出場日群組曲線</small>
        </div>
      </div>

      <p v-if="!isActionable" class="evidence-warning">
        時間切分樣本數、淨期望與 Profit Factor 尚未同時過門檻；規則會保留為研究觀察，通過前不顯示買進／技術減碼價位。
      </p>

      <div class="variant-line">
        <span class="variant-badge">{{ variant?.label || "目前版本" }}</span>
        <span>{{ exitPolicyLabel(variant?.exit_policy) }}</span>
        <span>全期 {{ integer(fullMetrics?.sample_count) }} 筆</span>
        <span>{{ isAvoid ? "避跌效益" : "淨平均" }} <b :class="metricTone(fullMetrics?.avg_return_pct)">{{ pct(fullMetrics?.avg_return_pct) }}</b></span>
        <span>勝率 {{ pct(fullMetrics?.win_rate_pct) }}</span>
        <span>PF {{ number(fullMetrics?.profit_factor, 2) }}</span>
        <span>截至 {{ payload.as_of || "-" }}</span>
      </div>

      <p class="coverage-note">
        {{ note || "這是依個股實際資料、最長十年的 K 線技術基線；法人、分點與集保只依各自實際覆蓋期判讀，不會冒充長期證據。" }}
      </p>
    </template>
  </section>
</template>

<script setup>
import { computed, onMounted, ref } from "vue";
import { cachedFetch, fetchJson } from "../stores/apiCache";

const props = defineProps({
  family: { type: String, required: true },
  title: { type: String, default: "" },
  note: { type: String, default: "" },
});

const loading = ref(false);
const error = ref("");
const payload = ref(null);

const familyResult = computed(() =>
  (payload.value?.families || []).find((item) => item.family === props.family) || null
);
const selectedVariantId = computed(() => {
  const selections = [...(familyResult.value?.selections || [])].reverse();
  return selections.find((item) => item?.selected_strategy_id)?.selected_strategy_id || null;
});
const variant = computed(() => {
  const matches = (payload.value?.variants || []).filter((item) => item.family === props.family);
  const fallback = [...matches].reverse().find((item) => item.optimized) || matches[0] || null;
  return matches.find((item) => item.id === selectedVariantId.value) || fallback;
});
const walkMetrics = computed(() => familyResult.value?.metrics || null);
const fullMetrics = computed(() => variant.value?.metrics || null);
const isAvoid = computed(() => variant.value?.direction === "avoid");
const evidenceGate = computed(() => payload.value?.evidence_policy?.family_gates?.[props.family] || null);
const isActionable = computed(() => {
  if (typeof evidenceGate.value?.actionable === "boolean") return evidenceGate.value.actionable;
  const avg = finite(walkMetrics.value?.avg_return_pct);
  const pf = finite(walkMetrics.value?.profit_factor);
  const winRate = finite(walkMetrics.value?.win_rate_pct);
  const profitFactorPassed = (pf != null && pf > 1) || (pf == null && winRate != null && winRate >= 100);
  return (walkMetrics.value?.status || familyResult.value?.status) === "ready"
    && Number(walkMetrics.value?.sample_count || 0) >= 30
    && avg != null
    && avg > 0
    && profitFactorPassed;
});

const familyNames = {
  breakout: "量價突破",
  boll_squeeze: "布林收斂突破",
  ma20_pullback: "月線回檔",
  floor_reversal: "地板反轉",
  distribution_warning: "出貨警示",
  persistent_momentum: "報酬持續性動能",
  signed_volume_continuation: "Signed-volume 量價延續",
  trend_filtered_reversion: "上升趨勢短線超跌",
  annual_high_proximity: "年度高點附近趨勢",
};

function familyLabel(value) {
  return familyNames[value] || value || "策略";
}

function exitPolicyLabel(value) {
  return ({
    time_or_emergency_stop: "時間出場＋災難停損",
    avoidance_horizon: "固定觀察期／避跌效益",
    bracket_trailing: "停損／停利＋移動停利",
  })[value] || "出場規則未標示";
}

function finite(value) {
  const n = Number(value);
  return value != null && Number.isFinite(n) ? n : null;
}

function pct(value) {
  const n = finite(value);
  return n == null ? "-" : `${n.toFixed(2)}%`;
}

function number(value, digits = 2) {
  const n = finite(value);
  return n == null ? "-" : n.toFixed(digits);
}

function profitFactor(metrics) {
  const pf = finite(metrics?.profit_factor);
  if (pf != null) return pf.toFixed(2);
  return finite(metrics?.win_rate_pct) >= 100 && Number(metrics?.sample_count || 0) > 0 ? "∞（無虧損）" : "-";
}

function integer(value) {
  const n = finite(value);
  return n == null ? "-" : Math.round(n).toLocaleString();
}

function interval(values) {
  if (!Array.isArray(values) || values.length !== 2 || values.some((v) => finite(v) == null)) return "-";
  return `${Number(values[0]).toFixed(1)}–${Number(values[1]).toFixed(1)}%`;
}

function metricTone(value) {
  const n = finite(value);
  if (n == null) return "muted";
  return n > 0 ? "positive" : n < 0 ? "negative" : "";
}

function statusLabel(value) {
  return value === "ready" ? "樣本可用" : "樣本不足";
}

async function load() {
  loading.value = true;
  error.value = "";
  try {
    payload.value = await cachedFetch(
      "/api/market/strategy-lab",
      () => fetchJson("/api/market/strategy-lab")
    );
  } catch (e) {
    error.value = e?.message || "載入失敗";
    payload.value = null;
  } finally {
    loading.value = false;
  }
}

onMounted(load);
</script>

<style scoped>
.evidence-card { border-left: 4px solid #175c73; }
.evidence-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 1rem; }
.evidence-head h2 { margin-bottom: 0; }
.evidence-head a { color: var(--accent); text-decoration: none; font-size: 0.82rem; font-weight: 700; white-space: nowrap; }
.eyebrow { margin: 0 0 0.18rem; color: #175c73; font-size: 0.68rem; font-weight: 800; letter-spacing: 0.05em; }
.evidence-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin-top: 0.9rem; border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
.evidence-grid > div { min-width: 0; padding: 0.8rem; border-right: 1px solid var(--border); }
.evidence-grid > div:last-child { border-right: 0; }
.evidence-grid span, .evidence-grid small { display: block; color: var(--muted); font-size: 0.7rem; }
.evidence-grid strong { display: block; margin: 0.2rem 0; font-size: 1.02rem; overflow-wrap: anywhere; }
.variant-line { display: flex; align-items: center; flex-wrap: wrap; gap: 0.45rem 0.85rem; margin-top: 0.8rem; color: var(--text-2); font-size: 0.78rem; }
.variant-badge { padding: 0.18rem 0.5rem; border-radius: 999px; background: var(--accent-weak); color: var(--accent); font-weight: 700; }
.coverage-note, .evidence-warning { margin: 0.8rem 0 0; padding: 0.55rem 0.65rem; border-radius: 8px; background: var(--warn-weak); color: var(--text-2); font-size: 0.76rem; line-height: 1.5; }
.evidence-warning { color: var(--warn); }
@media (max-width: 760px) {
  .evidence-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .evidence-grid > div:nth-child(2) { border-right: 0; }
  .evidence-grid > div:nth-child(-n+2) { border-bottom: 1px solid var(--border); }
  .evidence-head { align-items: center; }
}
@media (max-width: 480px) {
  .evidence-head { display: block; }
  .evidence-head a { display: inline-block; margin-top: 0.5rem; }
}
</style>
