<template>
  <div class="factor-badges" :aria-label="`因子狀態：${summary}`">
    <span
      v-for="item in normalized"
      :key="item.id"
      :class="['factor-badge', `state-${item.state || 'unknown'}`]"
      :title="tooltip(item)"
    >
      <i>{{ stateIcon(item.state) }}</i>{{ factorLabel(item.id) }}
    </span>
    <span v-if="!normalized.length" class="factor-badge state-unknown"><i>?</i>未提供因子明細</span>
  </div>
</template>

<script setup>
import { computed } from "vue";

const props = defineProps({
  items: { type: Array, default: () => [] },
});

const labels = {
  main_1d_buy: "主力1日",
  main_5d_buy: "主力5日",
  main_5d_sell: "主力5日轉賣",
  main_10d_buy: "主力10日",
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
  pattern_match: "型態分數",
  trade_plan: "進出計畫",
  volume_confirmation: "量能確認",
};

const sourceLabels = {
  broker_branch: "分點",
  institutional_proxy: "法人代理",
};

const normalized = computed(() => (props.items || []).filter((item) => item && item.id));
const summary = computed(() => normalized.value.map((item) => `${factorLabel(item.id)}${stateText(item.state)}`).join("、"));

function factorLabel(id) { return labels[id] || id; }
function stateText(state) { return ({ pass: "通過", fail: "未通過", bear: "偏空", neutral: "中性", unknown: "缺資料" })[state] || "缺資料"; }
function stateIcon(state) { return ({ pass: "✓", fail: "×", bear: "↓", neutral: "–", unknown: "?" })[state] || "?"; }
function valueText(value) {
  if (value == null || value === "") return "";
  const n = Number(value);
  return Number.isFinite(n) ? n.toLocaleString("zh-TW", { maximumFractionDigits: 2 }) : String(value);
}
function tooltip(item) {
  const chunks = [`${factorLabel(item.id)}：${stateText(item.state)}`];
  if (item.value != null) chunks.push(`數值 ${valueText(item.value)}`);
  if (item.source) chunks.push(`來源 ${sourceLabels[item.source] || item.source}`);
  return chunks.join("；");
}
</script>

<style scoped>
.factor-badges { display: flex; flex-wrap: wrap; gap: .28rem; min-width: 220px; }
.factor-badge { display: inline-flex; align-items: center; gap: .2rem; padding: .18rem .42rem; border-radius: 999px; background: var(--panel-2); color: var(--text-2); font-size: .68rem; font-weight: 650; white-space: nowrap; }
.factor-badge i { width: .8rem; font-style: normal; text-align: center; font-weight: 900; }
.state-pass { background: var(--positive-weak); color: var(--positive); }
.state-fail, .state-bear { background: var(--negative-weak); color: var(--negative); }
.state-neutral { background: var(--panel-2); color: var(--text-2); }
.state-unknown { background: var(--warn-weak); color: var(--warn); border: 1px dashed rgba(178,94,0,.35); }
</style>
