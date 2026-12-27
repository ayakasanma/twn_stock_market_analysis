<template>
  <section class="card evidence-card" :aria-busy="loading">
    <div class="evidence-head">
      <div class="evidence-title-wrap">
        <p class="eyebrow">WALK-FORWARD EVIDENCE</p>
        <div class="evidence-title-row">
          <h2>{{ title || `${familyLabel(family)}回測證據` }}</h2>
          <span v-if="payload?.status === 'ready'" :class="['gate-pill', gatePillTone]">{{ gatePillLabel }}</span>
          <span v-if="payload?.status === 'ready' && stressFragile" class="gate-pill warn-pill">壓力測試轉負</span>
        </div>
      </div>
      <router-link :to="{ path: '/strategies', query: { family } }">開啟策略實驗室</router-link>
    </div>

    <p v-if="loading" class="muted">讀取最長十年回測與樣本外驗證…</p>
    <p v-else-if="error" class="evidence-warning">回測證據暫時無法讀取：{{ error }}</p>
    <p v-else-if="payload?.status !== 'ready'" class="evidence-warning">
      回測尚未達可用狀態（{{ payload?.reason || payload?.status || "無資料" }}），本頁篩選結果不可視為已驗證勝率。
    </p>
    <template v-else>
      <div class="evidence-grid">
        <div>
          <span>{{ isAvoid ? "樣本外避跌效益" : "樣本外淨平均" }}</span>
          <strong class="num" :class="metricTone(walkMetrics?.avgReturnPct)">{{ signedPct(walkMetrics?.avgReturnPct) }}</strong>
          <small class="num">
            <template v-if="isAvoid">中位 {{ signedPct(walkMetrics?.medianReturnPct) }} · 空手避跌非放空</template>
            <template v-else>中位 {{ signedPct(walkMetrics?.medianReturnPct) }} · 壓力後 {{ signedPct(familyEvidence?.stressed?.avgReturnPct) }}</template>
          </small>
        </div>
        <div>
          <span>樣本外勝率</span>
          <strong class="num">{{ pct(walkMetrics?.winRatePct) }}</strong>
          <small class="num">95% CI {{ interval(walkMetrics?.winRateCi95) }}</small>
        </div>
        <div>
          <span>樣本 / 獲利因子</span>
          <strong class="num">{{ integer(walkMetrics?.sampleCount) }} / {{ profitFactorLabel }}</strong>
          <small class="num">
            {{ statusLabel(familyResult?.status || walkMetrics?.status) }}
            · 正年 {{ yearCoverageLabel }}
            <template v-if="walkMetrics?.payoffRatio != null"> · 賺賠 {{ number(walkMetrics.payoffRatio, 2) }}x</template>
          </small>
        </div>
        <div>
          <span>{{ hasSleeveDrawdown ? "1/H Sleeve 最大回落" : "尾端 P10 / 群組回落" }}</span>
          <strong class="num negative">
            {{ hasSleeveDrawdown ? pct(walkMetrics?.sleeveMaxDrawdownPct) : pct(walkMetrics?.p10ReturnPct ?? walkMetrics?.maxDrawdownPct) }}
          </strong>
          <small class="num">
            <template v-if="hasSleeveDrawdown">P10 {{ pct(walkMetrics?.p10ReturnPct) }} · 群組 {{ pct(walkMetrics?.maxDrawdownPct) }}</template>
            <template v-else>群組回落 {{ pct(walkMetrics?.maxDrawdownPct) }}（重疊樣本）</template>
          </small>
        </div>
      </div>

      <p v-if="gateStatus === 'unknown'" class="evidence-warning">
        後端尚未提供本家族的樣本外執行門檻判定（狀態未知）；在狀態明確前不顯示買進／技術減碼價位。
      </p>
      <p v-else-if="!isActionable" class="evidence-warning veto-warning">
        <strong>樣本外執行門檻未通過（僅研究觀察）：</strong>
        {{ gateReasonsText || "樣本數、淨期望與 Profit Factor 尚未同時達標" }}；通過前不顯示買進／技術減碼價位。
      </p>
      <p v-else-if="stressFragile" class="evidence-warning">
        <strong>成本敏感度提醒：</strong>本家族通過基準門檻，但額外加計 +0.20% 來回成本後淨平均為
        {{ signedPct(familyEvidence?.stressed?.avgReturnPct) }}（PF {{ familyEvidence?.stressed?.profitFactorLabel }}），執行邊際較薄。
      </p>

      <div class="variant-line">
        <span class="variant-badge">{{ variant?.label || "目前版本" }}</span>
        <span>{{ exitPolicyLabel(variant?.exit_policy) }}</span>
        <span class="num">全期診斷 {{ integer(fullMetrics?.sample_count) }} 筆</span>
        <span class="num">{{ isAvoid ? "避跌效益" : "淨平均" }} <b :class="metricTone(fullMetrics?.avg_return_pct)">{{ signedPct(fullMetrics?.avg_return_pct) }}</b></span>
        <span class="num">勝率 {{ pct(fullMetrics?.win_rate_pct) }}</span>
        <span class="num">PF {{ profitFactor(fullMetrics) }}</span>
        <span class="num">截至 {{ payload.as_of || "-" }}</span>
      </div>

      <p class="coverage-note">
        {{ note || "這是依個股實際資料、最長十年的 K 線技術基線；法人、分點與集保只依各自實際覆蓋期判讀，不會冒充長期證據。" }}
      </p>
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
  if (gateStatus.value === "actionable") return isAvoid.value ? "避跌門檻通過" : "樣本外門檻通過";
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
.num { font-variant-numeric: tabular-nums; }
.evidence-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 1rem; }
.evidence-title-wrap { min-width: 0; }
.evidence-title-row { display: flex; align-items: center; flex-wrap: wrap; gap: 0.45rem; }
.evidence-head h2 { margin-bottom: 0; }
.evidence-head a { color: var(--accent); text-decoration: none; font-size: 0.82rem; font-weight: 700; white-space: nowrap; }
.evidence-head a:hover { text-decoration: underline; }
.eyebrow { margin: 0 0 0.18rem; color: #175c73; font-size: 0.68rem; font-weight: 800; letter-spacing: 0.05em; }
.gate-pill { display: inline-flex; align-items: center; padding: 0.16rem 0.5rem; border-radius: 999px; font-size: 0.68rem; font-weight: 700; white-space: nowrap; }
.gate-pill.pass { background: var(--positive-weak); color: var(--positive); }
.gate-pill.avoid-pass { background: rgba(23, 92, 115, 0.12); color: #175c73; }
.gate-pill.fail { background: var(--negative-weak); color: var(--negative); }
.gate-pill.warn-pill { background: var(--warn-weak); color: var(--warn); }
.evidence-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin-top: 0.9rem; border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
.evidence-grid > div { min-width: 0; padding: 0.8rem; border-right: 1px solid var(--border); }
.evidence-grid > div:last-child { border-right: 0; }
.evidence-grid span, .evidence-grid small { display: block; color: var(--muted); font-size: 0.7rem; line-height: 1.4; }
.evidence-grid strong { display: block; margin: 0.2rem 0; font-size: 1.02rem; overflow-wrap: anywhere; }
.variant-line { display: flex; align-items: center; flex-wrap: wrap; gap: 0.45rem 0.85rem; margin-top: 0.8rem; color: var(--text-2); font-size: 0.78rem; }
.variant-badge { padding: 0.18rem 0.5rem; border-radius: 999px; background: var(--accent-weak); color: var(--accent); font-weight: 700; }
.coverage-note, .evidence-warning { margin: 0.8rem 0 0; padding: 0.55rem 0.65rem; border-radius: 8px; background: var(--warn-weak); color: var(--text-2); font-size: 0.76rem; line-height: 1.5; }
.evidence-warning { color: var(--warn); }
.evidence-warning.veto-warning { background: var(--negative-weak); color: var(--negative); }
@media (max-width: 760px) {
  .evidence-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .evidence-grid > div:nth-child(2) { border-right: 0; }
  .evidence-grid > div:nth-child(-n+2) { border-bottom: 1px solid var(--border); }
  .evidence-head { align-items: flex-start; }
}
@media (max-width: 480px) {
  .evidence-head { display: block; }
  .evidence-head a { display: inline-block; margin-top: 0.5rem; }
}
</style>
