<template>
  <section id="valuation-compare-tray" class="valuation-compare-tray" aria-label="估值比較清單">
    <header class="compare-head">
      <div class="compare-title-row">
        <h3>估值比較清單</h3>
        <span class="compare-count num">{{ items.length }}/{{ maxItems }}</span>
        <span v-if="limitReached || items.length >= maxItems" class="compare-limit-badge" role="status">
          已達上限 {{ items.length }}/{{ maxItems }}
        </span>
      </div>
      <div class="compare-actions">
        <button
          v-if="items.length"
          type="button"
          class="secondary compact"
          :aria-expanded="!collapsed"
          @click="collapsed = !collapsed"
        >
          {{ collapsed ? "展開比較" : "收合" }}
        </button>
        <button
          type="button"
          class="secondary compact"
          :disabled="!items.length"
          @click="$emit('clear')"
        >
          清除全部
        </button>
      </div>
    </header>

    <p v-if="!items.length" class="compare-empty">
      於估值列表或詳情面板點擊「比較」即可釘選 2–{{ maxItems }} 檔標的並排比較估值帶、合理價空間、倍數與殖利率。
    </p>

    <div v-else v-show="!collapsed" class="compare-body">
      <div class="compare-chips">
        <span v-for="item in items" :key="`chip-${item.stock_id}`" class="compare-chip">
          <button type="button" class="compare-chip-select" @click="$emit('select', item.stock_id)">
            <strong class="num">{{ item.stock_id }}</strong>
            <span>{{ item.name }}</span>
          </button>
          <button
            type="button"
            class="compare-chip-remove"
            :aria-label="`移除 ${item.stock_id}`"
            @click="$emit('remove', item.stock_id)"
          >
            ×
          </button>
        </span>
      </div>

      <p v-if="items.length < 2" class="compare-hint" role="status">
        已釘選 1 檔，再選擇 1 檔即可展開並排估值比較表。
      </p>

      <div v-else class="compare-table-wrap">
        <table class="compare-table">
          <thead>
            <tr>
              <th>項目</th>
              <th v-for="item in items" :key="`th-${item.stock_id}`" class="compare-stock-th">
                <div class="compare-th-inner">
                  <button type="button" class="compare-th-btn" @click="$emit('select', item.stock_id)">
                    <strong class="num">{{ item.stock_id }}</strong>
                    <span>{{ item.name }}</span>
                  </button>
                  <button
                    type="button"
                    class="compare-th-remove"
                    :aria-label="`從比較移除 ${item.stock_id}`"
                    @click="$emit('remove', item.stock_id)"
                  >
                    移除
                  </button>
                </div>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <th>股價</th>
              <td v-for="item in items" :key="`close-${item.stock_id}`" class="num strong-val">
                {{ formatFixed(item.current_close, 2) }}
              </td>
            </tr>
            <tr>
              <th>估值帶</th>
              <td v-for="item in items" :key="`tier-${item.stock_id}`">
                <span class="tier-pill" :class="tierClass(item.tier)">{{ item.tier }}</span>
              </td>
            </tr>
            <tr>
              <th>合理價空間</th>
              <td
                v-for="item in items"
                :key="`upside-${item.stock_id}`"
                class="num"
                :class="[toneClass(item.upside_to_fair_pct), { 'is-best': highlights.bestUpsideId === item.stock_id }]"
              >
                <strong>{{ formatSignedPercent(item.upside_to_fair_pct, 1) }}</strong>
                <small class="sub-val">{{ item.fair_range }}</small>
              </td>
            </tr>
            <tr>
              <th>PE / P/B / P/S</th>
              <td
                v-for="item in items"
                :key="`mult-${item.stock_id}`"
                class="num"
                :class="{ 'is-best': highlights.lowestPeId === item.stock_id }"
              >
                <span v-if="item.isPs" class="ps-tag">{{ item.multiple_label }}</span>
                <span v-else-if="item.isPb" class="pb-tag">{{ item.multiple_label }}</span>
                <template v-else>{{ item.multiple_label }}</template>
              </td>
            </tr>
            <tr>
              <th>P/B</th>
              <td v-for="item in items" :key="`pb-${item.stock_id}`" class="num">
                {{ formatPb(item.pb_ratio) }}
              </td>
            </tr>
            <tr>
              <th>殖利率</th>
              <td
                v-for="item in items"
                :key="`yield-${item.stock_id}`"
                class="num"
                :class="{ 'is-best': highlights.highestYieldId === item.stock_id }"
              >
                {{ formatPercent(item.dividend_yield, 2) }}
              </td>
            </tr>
            <tr>
              <th>預估 EPS</th>
              <td v-for="item in items" :key="`eps-${item.stock_id}`" class="num">
                <strong>{{ formatFixed(item.forecast_eps, 2) }}</strong>
                <small class="sub-val">{{ item.forecast_method_label }}</small>
              </td>
            </tr>
            <tr>
              <th>TTM EPS</th>
              <td v-for="item in items" :key="`ttm-${item.stock_id}`" class="num">
                {{ formatFixed(item.ttm_eps, 2) }}
              </td>
            </tr>
            <tr>
              <th>營收 YoY</th>
              <td
                v-for="item in items"
                :key="`yoy-${item.stock_id}`"
                class="num"
                :class="[toneClass(item.revenue_avg_yoy), { 'is-best': highlights.highestRevYoyId === item.stock_id }]"
              >
                {{ formatSignedPercent(item.revenue_avg_yoy, 1) }}
              </td>
            </tr>
            <tr>
              <th>估值模型</th>
              <td v-for="item in items" :key="`status-${item.stock_id}`">
                <span class="status-pill">{{ item.status_label }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </section>
</template>

<script setup>
import { ref, watch } from "vue";
import {
  MAX_COMPARE_STOCKS,
  formatFixed,
  formatPb,
  formatPercent,
  formatSignedPercent,
  valuationFinite,
} from "../../models/valuationModel.js";

const props = defineProps({
  items: { type: Array, default: () => [] },
  highlights: { type: Object, default: () => ({}) },
  maxItems: { type: Number, default: MAX_COMPARE_STOCKS },
  limitReached: { type: Boolean, default: false },
});

defineEmits(["remove", "clear", "select"]);

const collapsed = ref(false);

watch(
  () => props.items.length,
  (nextLen, prevLen) => {
    if (nextLen > prevLen && nextLen >= 1) {
      collapsed.value = false;
    }
  },
);

function toneClass(value) {
  const n = valuationFinite(value);
  if (n === null || n === 0) return "";
  return n > 0 ? "positive" : "negative";
}

function tierClass(tier) {
  if (tier === "特價") return "tier-special";
  if (tier === "便宜") return "tier-cheap";
  if (tier === "合理") return "tier-fair";
  if (tier === "偏高") return "tier-high";
  if (tier === "昂貴") return "tier-expensive";
  if (tier === "瘋狂") return "tier-crazy";
  return "tier-unknown";
}
</script>

<style scoped>
.valuation-compare-tray {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 0.85rem 1rem;
  box-shadow: var(--shadow);
  min-width: 0;
  max-width: 100%;
}

.compare-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.75rem;
  flex-wrap: wrap;
}

.compare-title-row {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  flex-wrap: wrap;
}

.compare-title-row h3 {
  margin: 0;
  font-size: 0.98rem;
}

.compare-count {
  padding: 0.12rem 0.5rem;
  border-radius: 999px;
  background: var(--accent-weak);
  color: var(--accent);
  font-size: 0.76rem;
  font-weight: 700;
}

.compare-limit-badge {
  padding: 0.12rem 0.5rem;
  border-radius: 999px;
  background: var(--warn-weak);
  color: var(--warn);
  font-size: 0.74rem;
  font-weight: 700;
}

.compare-actions {
  display: flex;
  gap: 0.4rem;
  align-items: center;
}

.compare-actions button.compact {
  padding: 0.34rem 0.65rem;
  font-size: 0.78rem;
  border-radius: 7px;
}

.compare-empty,
.compare-hint {
  margin: 0.55rem 0 0;
  color: var(--muted);
  font-size: 0.82rem;
}

.compare-body {
  margin-top: 0.65rem;
  min-width: 0;
  max-width: 100%;
}

.compare-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
}

.compare-chip {
  display: inline-flex;
  align-items: center;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--panel);
  overflow: hidden;
  font-size: 0.78rem;
}

.compare-chip-select {
  display: inline-flex;
  align-items: center;
  gap: 0.3rem;
  border: 0;
  background: transparent;
  color: var(--text);
  padding: 0.24rem 0.5rem;
  cursor: pointer;
  box-shadow: none;
  font-size: inherit;
}

.compare-chip-select:hover {
  color: var(--accent);
}

.compare-chip-remove {
  border: 0;
  border-left: 1px solid var(--border);
  background: transparent;
  color: var(--muted);
  padding: 0.22rem 0.48rem;
  cursor: pointer;
  box-shadow: none;
  font-size: 0.88rem;
  line-height: 1;
}

.compare-chip-remove:hover {
  color: var(--negative);
  background: var(--negative-weak);
}

.compare-table-wrap {
  margin-top: 0.7rem;
  overflow-x: auto;
  max-width: 100%;
  border: 1px solid var(--border);
  border-radius: 8px;
}

.compare-table {
  width: 100%;
  min-width: 480px;
  border-collapse: separate;
  border-spacing: 0;
  font-size: 0.82rem;
}

.compare-table th,
.compare-table td {
  padding: 0.5rem 0.65rem;
  border-bottom: 1px solid var(--border);
  text-align: left;
  vertical-align: middle;
}

.compare-table tbody tr:last-child th,
.compare-table tbody tr:last-child td {
  border-bottom: 0;
}

.compare-table tbody th {
  width: 112px;
  background: var(--panel);
  color: var(--text-2);
  font-weight: 700;
  white-space: nowrap;
}

.compare-table thead th {
  background: var(--panel);
  border-bottom: 1px solid var(--border-strong);
}

.compare-th-inner {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.4rem;
}

.compare-th-btn {
  display: inline-flex;
  flex-direction: column;
  align-items: flex-start;
  border: 0;
  background: transparent;
  color: var(--text);
  padding: 0;
  cursor: pointer;
  box-shadow: none;
  text-align: left;
}

.compare-th-btn:hover {
  color: var(--accent);
}

.compare-th-btn span {
  font-size: 0.74rem;
  color: var(--muted);
  font-weight: 500;
}

.compare-th-remove {
  border: 1px solid var(--border);
  background: var(--card);
  color: var(--muted);
  border-radius: 5px;
  padding: 0.14rem 0.4rem;
  font-size: 0.72rem;
  cursor: pointer;
  box-shadow: none;
}

.compare-th-remove:hover {
  border-color: var(--negative);
  color: var(--negative);
}

.strong-val {
  font-weight: 700;
}

.sub-val {
  display: block;
  margin-top: 0.1rem;
  color: var(--muted);
  font-size: 0.72rem;
  font-weight: 500;
}

.is-best {
  background: var(--positive-weak);
}

.tier-pill,
.ps-tag,
.pb-tag,
.status-pill {
  display: inline-flex;
  align-items: center;
  padding: 0.14rem 0.45rem;
  border-radius: 6px;
  font-size: 0.74rem;
  font-weight: 700;
  white-space: nowrap;
}

.ps-tag { color: var(--warn); background: var(--warn-weak); }
.pb-tag { color: var(--accent); background: var(--accent-weak); }
.status-pill { color: var(--text-2); background: var(--panel); }
.tier-special { color: #0b6e3b; background: rgba(31, 138, 76, 0.12); }
.tier-cheap { color: #2f7d32; background: rgba(85, 169, 94, 0.14); }
.tier-fair { color: #6f7729; background: rgba(121, 139, 61, 0.16); }
.tier-high { color: #9a5d00; background: rgba(183, 121, 31, 0.14); }
.tier-expensive { color: #a13d44; background: rgba(180, 83, 90, 0.14); }
.tier-crazy { color: #7a2f68; background: rgba(143, 58, 120, 0.14); }
.tier-unknown { color: var(--muted); background: var(--panel); }

.num { font-variant-numeric: tabular-nums; }
.positive { color: var(--positive); }
.negative { color: var(--negative); }
</style>
