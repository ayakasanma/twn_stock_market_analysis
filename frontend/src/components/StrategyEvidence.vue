<template>
  <section class="card evidence-card" :aria-busy="loading">
    <div class="evidence-head">
      <div class="evidence-title-row">
        <h2>{{ title || `${familyLabel(family)}回測證據` }}</h2>
        <span v-if="payload?.status === 'ready'" :class="['gate-pill', gatePillTone]">{{ gatePillLabel }}</span>
        <span v-if="payload?.status === 'ready' && stressFragile" class="gate-pill warn-pill">壓力轉負</span>
      </div>
      <div class="evidence-head-actions">
        <span v-if="payload?.status === 'ready' && payload.as_of" class="evidence-asof num">截至 {{ payload.as_of }}</span>
        <router-link :to="{ path: '/strategies', query: { family } }">完整回測 →</router-link>
      </div>
    </div>

    <p v-if="loading" class="muted evidence-state">讀取樣本外回測證據…</p>
    <p v-else-if="error" class="evidence-warning">回測證據暫時無法讀取：{{ error }}</p>
    <p v-else-if="payload?.status !== 'ready'" class="evidence-warning">
      回測尚未就緒（{{ payload?.reason || payload?.status || "無資料" }}），目前篩選名單僅供參考。
    </p>
    <template v-else>
      <div class="evidence-grid">
        <div>
          <span>{{ isAvoid ? "樣本外避跌效益" : "樣本外淨平均" }}</span>
          <strong class="num" :class="metricTone(walkMetrics?.avgReturnPct)">{{ signedPct(walkMetrics?.avgReturnPct) }}</strong>
          <small class="num">
            <template v-if="isAvoid">中位 {{ signedPct(walkMetrics?.medianReturnPct) }} · 非放空</template>
            <template v-else>壓力後 {{ signedPct(familyEvidence?.stressed?.avgReturnPct) }} · 中位 {{ signedPct(walkMetrics?.medianReturnPct) }}</template>
          </small>
        </div>
        <div>
          <span>樣本外勝率</span>
          <strong class="num">{{ pct(walkMetrics?.winRatePct) }}</strong>
          <small class="num">95% CI {{ interval(walkMetrics?.winRateCi95) }}</small>
        </div>
        <div>
          <span>樣本數 / PF</span>
          <strong class="num">{{ integer(walkMetrics?.sampleCount) }} / {{ profitFactorLabel }}</strong>
          <small class="num">
            正年 {{ yearCoverageLabel }}
            <template v-if="walkMetrics?.payoffRatio != null"> · 賺賠 {{ number(walkMetrics.payoffRatio, 2) }}x</template>
            <template v-else-if="(familyResult?.status || walkMetrics?.status) !== 'ready'"> · 樣本不足</template>
          </small>
        </div>
        <div :title="hasSleeveDrawdown ? '每日 1/H 資金分槽最大回落' : '等權重疊樣本群組回落'">
          <span>{{ hasSleeveDrawdown ? "分槽最大回落" : "尾端 P10" }}</span>
          <strong class="num negative">
            {{ hasSleeveDrawdown ? pct(walkMetrics?.sleeveMaxDrawdownPct) : pct(walkMetrics?.p10ReturnPct ?? walkMetrics?.maxDrawdownPct) }}
          </strong>
          <small class="num">
            <template v-if="hasSleeveDrawdown">尾端 P10 {{ pct(walkMetrics?.p10ReturnPct) }}</template>
            <template v-else>群組回落 {{ pct(walkMetrics?.maxDrawdownPct) }}</template>
          </small>
        </div>
      </div>

      <p v-if="gateStatus === 'unknown'" class="evidence-warning">
        尚未取得本家族的樣本外門檻判定（狀態未知），不顯示買進／減碼價位。
      </p>
      <p v-else-if="!isActionable" class="evidence-warning veto-warning">
        <strong>樣本外門檻未過（僅研究觀察）：</strong>
        {{ gateReasonsText || "樣本數、淨期望與 PF 尚未同時達標" }}，不顯示交易價位。
      </p>
      <p v-else-if="stressFragile" class="evidence-warning">
        <strong>成本敏感提醒：</strong>加計 +0.20% 來回成本後淨平均為
        {{ signedPct(familyEvidence?.stressed?.avgReturnPct) }}（PF {{ familyEvidence?.stressed?.profitFactorLabel }}），執行邊際較薄。
      </p>

      <details class="ui-disclosure evidence-more">
        <summary>
          <span>版本明細與資料邊界</span>
          <span class="more-summary-meta">{{ variant?.label || "目前版本" }} · {{ exitPolicyLabel(variant?.exit_policy) }}</span>
        </summary>
        <div class="ui-disclosure__body">
          <div class="variant-line num">
            <span class="variant-badge">{{ variant?.label || "目前版本" }}</span>
            <span>{{ exitPolicyLabel(variant?.exit_policy) }}</span>
            <span>全期診斷 {{ integer(fullMetrics?.sample_count) }} 筆</span>
            <span>{{ isAvoid ? "避跌效益" : "淨平均" }} <b :class="metricTone(fullMetrics?.avg_return_pct)">{{ signedPct(fullMetrics?.avg_return_pct) }}</b></span>
            <span>勝率 {{ pct(fullMetrics?.win_rate_pct) }}</span>
            <span>PF {{ profitFactor(fullMetrics) }}</span>
          </div>
          <p class="coverage-note">
            {{ note || "依個股實際歷史 K 線（最長十年）建立之技術基線；法人、分點與集保只依各自實際覆蓋期判讀，不冒充長期證據。" }}
          </p>
        </div>
      </details>
    </template>
  </section>
</template>

<script setup>
import { computed, onMounted, ref, shallowRef } from "vue";
import { cachedFetch, fetchJson } from "../stores/apiCache";
import {
  buildStrategyEvidence,
  evidenceNumber,
  formatGateReason,
  formatProfitFactor,
  isStressFragile,
  strategyExitPolicyLabel,
  strategyFamilyLabel,
} from "../models/strategyEvidenceModel.js";

const props = defineProps({
  family: { type: String, required: true },
  title: { type: String, default: "" },
  note: { type: String, default: "" },
});

const loading = ref(false);
const error = ref("");
const payload = shallowRef(null);

const allEvidence = computed(() => buildStrategyEvidence(payload.value, { evidenceOnly: false, sortBy: "stress" }));
const familyEvidence = computed(() =>
  [...allEvidence.value.long, ...allEvidence.value.avoid].find((row) => row.family === props.family) || null
);
const familyResult = computed(() =>
  (payload.value?.families || []).find((item) => item.family === props.family) || null
);
const selectedVariantId = computed(() => {
  if (familyEvidence.value?.latestTest?.selectedStrategyId) return familyEvidence.value.latestTest.selectedStrategyId;
  const selections = [...(familyResult.value?.selections || [])].reverse();
  return selections.find((item) => item?.selected_strategy_id)?.selected_strategy_id || null;
});
const variant = computed(() => {
  const matches = (payload.value?.variants || []).filter((item) => item.family === props.family);
  const fallback = [...matches].reverse().find((item) => item.optimized) || matches[0] || null;
  return matches.find((item) => item.id === selectedVariantId.value) || fallback;
});
const walkMetrics = computed(() => familyEvidence.value?.metrics || null);
const fullMetrics = computed(() => variant.value?.metrics || null);
const isAvoid = computed(() => (familyEvidence.value?.direction || variant.value?.direction) === "avoid");
const evidenceGate = computed(() => payload.value?.evidence_policy?.family_gates?.[props.family] || null);
// Strictly follow backend family_gates; never infer actionable status from metrics.
const gateStatus = computed(() => {
  if (typeof evidenceGate.value?.actionable === "boolean") {
    return evidenceGate.value.actionable ? "actionable" : "blocked";
  }
  return "unknown";
});
const isActionable = computed(() => gateStatus.value === "actionable");
const stressFragile = computed(() => isStressFragile(familyEvidence.value));
const hasSleeveDrawdown = computed(() => walkMetrics.value?.sleeveMaxDrawdownPct != null);

const gatePillLabel = computed(() => {
  if (gateStatus.value === "actionable") return isAvoid.value ? "避跌門檻通過" : "樣本外通過";
  if (gateStatus.value === "blocked") return "門檻未過・僅研究";
  return "門檻未知（鎖定）";
});
const gatePillTone = computed(() => {
  if (gateStatus.value === "actionable") return isAvoid.value ? "avoid-pass" : "pass";
  if (gateStatus.value === "blocked") return "fail";
  return "warn-pill";
});
const gateReasonsText = computed(() => {
  const codes = Array.isArray(evidenceGate.value?.reason_codes) ? evidenceGate.value.reason_codes : [];
  return codes.map(formatGateReason).join("、");
});
const profitFactorLabel = computed(() => {
  const label = walkMetrics.value?.profitFactorLabel;
  return !label || label === "未知" ? "-" : label;
});
const yearCoverageLabel = computed(() => {
  const pos = familyEvidence.value?.positiveYears;
  const tot = familyEvidence.value?.testYears;
  return pos == null || tot == null ? "-" : `${pos}/${tot}`;
});

function familyLabel(value) { return strategyFamilyLabel(value); }
function exitPolicyLabel(value) { return strategyExitPolicyLabel(value); }
function pct(value) {
  const n = evidenceNumber(value);
  return n == null ? "-" : `${n.toFixed(2)}%`;
}
function signedPct(value) {
  const n = evidenceNumber(value);
  return n == null ? "-" : `${n > 0 ? "+" : ""}${n.toFixed(2)}%`;
}
function number(value, digits = 2) {
  const n = evidenceNumber(value);
  return n == null ? "-" : n.toFixed(digits);
}
function profitFactor(metrics) {
  const label = formatProfitFactor(metrics);
  return label === "未知" ? "-" : label;
}
function integer(value) {
  const n = evidenceNumber(value);
  return n == null ? "-" : Math.round(n).toLocaleString();
}
function interval(values) {
  if (!Array.isArray(values) || values.length !== 2 || values.some((v) => evidenceNumber(v) == null)) return "-";
  return `${evidenceNumber(values[0]).toFixed(1)}–${evidenceNumber(values[1]).toFixed(1)}%`;
}
function metricTone(value) {
  const n = evidenceNumber(value);
  if (n == null) return "muted";
  return n > 0 ? "positive" : n < 0 ? "negative" : "";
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
.evidence-card { border-left: 4px solid #175c73; padding: 0.95rem 1.1rem; }
.num { font-variant-numeric: tabular-nums; }
.evidence-head { display: flex; align-items: center; justify-content: space-between; gap: 0.75rem 1rem; flex-wrap: wrap; }
.evidence-title-row { display: flex; align-items: center; flex-wrap: wrap; gap: 0.45rem; min-width: 0; }
.evidence-head h2 { margin: 0; font-size: 1rem; }
.evidence-head-actions { display: inline-flex; align-items: center; gap: 0.75rem; flex-shrink: 0; }
.evidence-asof { color: var(--muted); font-size: 0.76rem; }
.evidence-head a { color: var(--accent); text-decoration: none; font-size: 0.8rem; font-weight: 700; white-space: nowrap; }
.evidence-head a:hover { text-decoration: underline; }
.evidence-state { margin: 0.6rem 0 0; font-size: 0.8rem; }

.gate-pill { display: inline-flex; align-items: center; padding: 0.16rem 0.52rem; border-radius: 999px; font-size: 0.75rem; font-weight: 700; white-space: nowrap; }
.gate-pill.pass { background: var(--positive-weak); color: var(--positive); }
.gate-pill.avoid-pass { background: rgba(23, 92, 115, 0.12); color: #175c73; }
.gate-pill.fail { background: var(--negative-weak); color: var(--negative); }
.gate-pill.warn-pill { background: var(--warn-weak); color: var(--warn); }

.evidence-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin-top: 0.75rem; border: 1px solid var(--border); border-radius: 10px; overflow: hidden; background: var(--panel); }
.evidence-grid > div { min-width: 0; padding: 0.65rem 0.75rem; border-right: 1px solid var(--border); }
.evidence-grid > div:last-child { border-right: 0; }
.evidence-grid span, .evidence-grid small { display: block; color: var(--muted); font-size: 0.75rem; line-height: 1.4; }
.evidence-grid strong { display: block; margin: 0.16rem 0; font-size: 1rem; overflow-wrap: anywhere; }

.evidence-warning { margin: 0.65rem 0 0; padding: 0.5rem 0.68rem; border-radius: 8px; background: var(--warn-weak); color: var(--warn); font-size: 0.78rem; line-height: 1.5; }
.evidence-warning.veto-warning { background: var(--negative-weak); color: var(--negative); }

.evidence-more { margin: 0.65rem 0 0; background: var(--panel); }
.evidence-more > summary { padding: 0.48rem 0.72rem; font-size: 0.78rem; }
.more-summary-meta { margin-left: auto; color: var(--muted); font-weight: 500; font-size: 0.75rem; }
.evidence-more .ui-disclosure__body { padding: 0.6rem 0.75rem 0.72rem; display: grid; gap: 0.5rem; }
.variant-line { display: flex; align-items: center; flex-wrap: wrap; gap: 0.4rem 0.8rem; color: var(--text-2); font-size: 0.78rem; }
.variant-badge { padding: 0.16rem 0.5rem; border-radius: 999px; background: var(--accent-weak); color: var(--accent); font-weight: 700; font-size: 0.75rem; }
.coverage-note { margin: 0; color: var(--muted); font-size: 0.78rem; line-height: 1.55; }

@media (max-width: 760px) {
  .evidence-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .evidence-grid > div:nth-child(2) { border-right: 0; }
  .evidence-grid > div:nth-child(-n+2) { border-bottom: 1px solid var(--border); }
}
@media (max-width: 480px) {
  .evidence-head { align-items: flex-start; }
  .evidence-head-actions { width: 100%; justify-content: space-between; }
}
</style>
