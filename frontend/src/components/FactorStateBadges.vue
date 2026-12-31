<template>
  <span v-if="!normalized.length" class="factor-empty" title="未提供因子明細">—</span>
  <details v-else-if="compact" class="factor-compact" :aria-label="`因子狀態：${summary}`">
    <summary :class="['factor-summary', summaryTone]" :title="summary">
      <span class="factor-summary-text">{{ compactLabel }}</span>
      <span v-if="unknownCount > 0" class="factor-summary-unknown">缺 {{ unknownCount }}</span>
    </summary>
    <div class="factor-badges factor-badges--panel">
      <span
        v-for="item in normalized"
        :key="item.id"
        :class="['factor-badge', badgeClass(item.state)]"
        :title="tooltip(item)"
      >
        <i>{{ stateIcon(item.state) }}</i>{{ factorLabel(item.id) }}
      </span>
    </div>
  </details>
  <div v-else class="factor-badges" :aria-label="`因子狀態：${summary}`">
    <span
      v-for="item in normalized"
      :key="item.id"
      :class="['factor-badge', badgeClass(item.state)]"
      :title="tooltip(item)"
    >
      <i>{{ stateIcon(item.state) }}</i>{{ factorLabel(item.id) }}
    </span>
  </div>
</template>

<script setup>
import { computed } from "vue";

const props = defineProps({
  items: { type: Array, default: () => [] },
  compact: { type: Boolean, default: false },
  summaryLabel: { type: String, default: "" },
  polarity: { type: String, default: "bullish" },
});

const labels = {
  main_1d_buy: "主力1日",
  main_5d_buy: "主力5日",
  main_5d_sell: "主力5日轉賣",
  main_10d_buy: "主力10日",
  capital_flow_5d: "近5日資金流",
  tdcc_concentration: "集保集中",
  tdcc_dispersion: "集保分散",
  top_branch_20pct: "最大分點20%",
  top10_buy_balance: "前十大買優",
  trust_volume_ratio_10pct: "投信量比10%",
  trust_two_day_buy: "投信連2買",
  trust_2d_sell: "投信2日轉賣",
  retail_selling: "散戶減少",
  custodian_accounts_decreasing: "集保戶減",
  custodian_concentration: "集保集中",
  price_runup: "短線漲多",
  main_force_selling: "主力連賣",
  retail_buying: "散戶增持",
  custodian_accounts_rising: "集保戶增",
  max_branch: "最大主力",
  top10_branch: "前十大主力",
  foreign_consecutive: "外資連續",
  trust_consecutive: "投信連續",
  foreign_turn: "外資轉向",
  trust_turn: "投信轉向",
  kd_cross: "KD交叉",
  technical_breakout: "技術突破",
  trust_new_entry: "投信初介入",
  industry_consensus: "族群共識",
  fundamental_growth: "營收獲利成長",
  pattern_match: "型態分數",
  trade_plan: "進出計畫",
  volume_confirmation: "量能確認",
};

const sourceLabels = {
  broker_branch: "分點",
  institutional_proxy: "法人代理",
  institutional_daily: "法人",
  tdcc_small_accounts_levels_1_5: "集保小額",
  tdcc_total_accounts: "集保總戶數",
  tdcc: "集保",
  tdcc_stale: "集保過期",
};

const isRiskMode = computed(() => props.polarity === "risk");
const normalized = computed(() => (props.items || []).filter((item) => item && item.id));
const passCount = computed(() => normalized.value.filter((item) => item.state === "pass").length);
const failCount = computed(() => normalized.value.filter((item) => item.state === "fail" || item.state === "bear").length);
const unknownCount = computed(() => normalized.value.filter((item) => !item.state || item.state === "unknown").length);
const availableCount = computed(() => Math.max(0, normalized.value.length - unknownCount.value));
const summary = computed(() => normalized.value.map((item) => `${factorLabel(item.id)}${stateText(item.state)}`).join("、"));
const compactLabel = computed(() => {
  if (props.summaryLabel) return props.summaryLabel;
  if (!availableCount.value) return "無可用因子";
  if (isRiskMode.value) return `! 命中 ${passCount.value} / ${availableCount.value}`;
  return `✓ ${passCount.value} / ${availableCount.value}`;
});
const summaryTone = computed(() => {
  if (!availableCount.value) return "state-unknown";
  if (isRiskMode.value) {
    return passCount.value > 0 ? "state-risk-hit" : "state-neutral";
  }
  if (passCount.value > 0 && passCount.value >= failCount.value) return "state-pass";
  if (failCount.value > passCount.value) return "state-fail";
  return "state-neutral";
});

function own(map, key) {
  return typeof key === "string" && Object.hasOwn(map, key) ? map[key] : undefined;
}
function factorLabel(id) { return own(labels, id) || id; }
function badgeClass(state) {
  const s = state || "unknown";
  if (isRiskMode.value) {
    if (s === "pass" || s === "bear") return "state-risk-hit";
    if (s === "fail" || s === "neutral") return "state-neutral";
    return "state-unknown";
  }
  return `state-${s}`;
}
function stateText(state) {
  if (isRiskMode.value) {
    return own({ pass: "命中", fail: "未命中", bear: "命中", neutral: "未命中", unknown: "缺資料" }, state) || "缺資料";
  }
  return own({ pass: "通過", fail: "未通過", bear: "偏空", neutral: "中性", unknown: "缺資料" }, state) || "缺資料";
}
function stateIcon(state) {
  if (isRiskMode.value) {
    return own({ pass: "!", fail: "–", bear: "!", neutral: "–", unknown: "?" }, state) || "?";
  }
  return own({ pass: "✓", fail: "×", bear: "↓", neutral: "–", unknown: "?" }, state) || "?";
}
function valueText(value) {
  if (value == null || value === "") return "";
  const n = Number(value);
  return Number.isFinite(n) ? n.toLocaleString("zh-TW", { maximumFractionDigits: 2 }) : String(value);
}
function tooltip(item) {
  const chunks = [`${factorLabel(item.id)}：${stateText(item.state)}`];
  if (item.value != null) chunks.push(`數值 ${valueText(item.value)}`);
  if (item.source) chunks.push(`來源 ${own(sourceLabels, item.source) || item.source}`);
  return chunks.join("；");
}
</script>

<style scoped>
.factor-empty { color: var(--muted); font-size: 0.8rem; }
.factor-badges { display: flex; flex-wrap: wrap; gap: 0.3rem; min-width: 0; }
.factor-badges--panel { margin-top: 0.4rem; max-width: 300px; }
.factor-badge {
  display: inline-flex;
  align-items: center;
  gap: 0.22rem;
  padding: 0.18rem 0.48rem;
  border-radius: 999px;
  background: var(--panel);
  color: var(--text-2);
  font-size: 0.74rem;
  font-weight: 600;
  white-space: nowrap;
  line-height: 1.3;
}
.factor-badge i { width: 0.78rem; font-style: normal; text-align: center; font-weight: 800; }
.state-pass { background: var(--positive-weak); color: var(--positive); }
.state-fail, .state-bear, .state-risk-hit { background: var(--negative-weak); color: var(--negative); }
.state-neutral { background: var(--panel); color: var(--text-2); }
.state-unknown { background: var(--panel); color: var(--muted); border: 1px solid var(--border); font-weight: 500; }

.factor-compact { display: inline-block; min-width: 0; }
.factor-summary {
  list-style: none;
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  padding: 0.2rem 0.55rem;
  border-radius: 999px;
  font-size: 0.76rem;
  font-weight: 650;
  cursor: pointer;
  white-space: nowrap;
  user-select: none;
  font-variant-numeric: tabular-nums;
}
.factor-summary::-webkit-details-marker { display: none; }
.factor-summary::after {
  content: "";
  width: 5px;
  height: 5px;
  border-right: 1.5px solid currentColor;
  border-bottom: 1.5px solid currentColor;
  transform: rotate(45deg);
  margin-top: -2px;
  opacity: 0.7;
  transition: transform 0.15s ease;
}
.factor-compact[open] > .factor-summary::after {
  transform: rotate(-135deg);
  margin-top: 2px;
}
.factor-summary-unknown {
  font-size: 0.74rem;
  font-weight: 500;
  opacity: 0.8;
}
</style>
