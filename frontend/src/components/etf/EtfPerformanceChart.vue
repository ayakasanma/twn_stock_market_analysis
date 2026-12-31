<template>
  <section class="etf-tool-card etf-perf-curve" aria-label="ETF 累積報酬走勢圖">
    <div class="etf-perf-curve__head">
      <div>
        <h3>累積報酬走勢</h3>
        <span class="num">
          {{ basis === "total_return" ? "含現金配息再投入" : "價格報酬（未含息）" }}
          <template v-if="chartData.commonStartDate && chartData.endDate">
            · 共同起點 {{ chartData.commonStartDate }}～{{ chartData.endDate }}（起點 = 0%）
          </template>
        </span>
      </div>
      <div v-if="chartData.series.length && activeReadout" class="etf-perf-curve__readout num">
        <strong>{{ activeReadout.date }}</strong>
        <span
          v-for="entry in activeReadout.entries"
          :key="`readout-${entry.etf_id}`"
          class="etf-perf-curve__readout-item"
        >
          <i class="etf-perf-curve__dot" :style="{ backgroundColor: entry.color }"></i>
          <span>{{ entry.etf_id }}</span>
          <b :class="returnTone(entry.returnPct)">{{ formatMetricPercent(entry.returnPct, 2) }}</b>
        </span>
      </div>
    </div>

    <p v-if="chartData.trimmedByOverlap" class="etf-perf-curve__notice num">
      共同重疊起點受限於 {{ chartData.limitingEtfIds.join("、") }} 可用連續區間，已自動對齊自 {{ chartData.commonStartDate }} 起算。
    </p>

    <div v-if="!chartData.series.length" class="etf-perf-curve__empty">
      <strong>{{ emptyHeadline }}</strong>
      <span>{{ emptyDetail }}</span>
      <button
        v-if="canSwitchToPriceBasis"
        type="button"
        class="etf-perf-curve__switch"
        @click="emit('update:basis', 'price')"
      >
        改看價格報酬曲線
      </button>
    </div>

    <template v-else>
      <div class="etf-perf-curve__canvas">
        <svg
          ref="svgRef"
          class="etf-perf-curve__svg"
          :viewBox="`0 0 ${VIEW_WIDTH} ${VIEW_HEIGHT}`"
          role="img"
          :aria-label="chartAriaLabel"
          @mousemove="onPointerMove"
          @mouseleave="hoveredDate = ''"
          @touchmove.passive="onTouchMove"
          @touchend="hoveredDate = ''"
        >
          <g class="etf-perf-curve__grid">
            <line
              v-for="tick in yTicks"
              :key="`y-${tick.value}`"
              :x1="PAD.left"
              :x2="VIEW_WIDTH - PAD.right"
              :y1="tick.y"
              :y2="tick.y"
            />
            <text
              v-for="tick in yTicks"
              :key="`yl-${tick.value}`"
              :x="PAD.left - 8"
              :y="tick.y + 4"
              text-anchor="end"
            >
              {{ tick.label }}
            </text>
          </g>

          <line
            v-if="zeroY !== null"
            class="etf-perf-curve__zero"
            :x1="PAD.left"
            :x2="VIEW_WIDTH - PAD.right"
            :y1="zeroY"
            :y2="zeroY"
          />

          <g class="etf-perf-curve__x-axis">
            <text
              v-for="tick in xTicks"
              :key="`x-${tick.date}`"
              :x="tick.x"
              :y="VIEW_HEIGHT - 10"
              :text-anchor="tick.anchor"
            >
              {{ tick.label }}
            </text>
          </g>

          <path
            v-for="series in plottedPaths"
            :key="`line-${series.etf_id}`"
            class="etf-perf-curve__line"
            :d="series.path"
            :stroke="series.color"
            fill="none"
          />

          <line
            v-if="activeCursorX !== null"
            class="etf-perf-curve__cursor"
            :x1="activeCursorX"
            :x2="activeCursorX"
            :y1="PAD.top"
            :y2="VIEW_HEIGHT - PAD.bottom"
          />

          <circle
            v-for="dot in activeDots"
            :key="`dot-${dot.etf_id}`"
            :cx="dot.x"
            :cy="dot.y"
            r="4.2"
            :fill="dot.color"
            stroke="var(--card, #ffffff)"
            stroke-width="2"
          />

          <rect
            :x="PAD.left"
            :y="PAD.top"
            :width="PLOT_WIDTH"
            :height="PLOT_HEIGHT"
            fill="transparent"
          />
        </svg>
      </div>

      <div class="etf-perf-curve__legend">
        <span
          v-for="series in chartData.series"
          :key="`legend-${series.etf_id}`"
          class="etf-perf-curve__legend-item"
        >
          <i class="etf-perf-curve__dot" :style="{ backgroundColor: series.color }"></i>
          <strong class="num">{{ series.etf_id }}</strong>
          <span class="etf-perf-curve__legend-name">{{ series.name }}</span>
          <b class="num" :class="returnTone(series.latestReturnPct)">{{ formatMetricPercent(series.latestReturnPct, 2) }}</b>
        </span>
      </div>
    </template>

    <div v-if="chartData.excluded.length" class="etf-perf-curve__excluded">
      <span>未繪製標的：</span>
      <span
        v-for="item in chartData.excluded"
        :key="`excluded-${item.etf_id}`"
        class="etf-perf-curve__excluded-chip num"
      >
        {{ item.etf_id }}（{{ excludedReasonLabel(item.reason) }}）
      </span>
    </div>
  </section>
</template>

<script setup>
import { computed, ref, watch } from "vue";
import { buildPerformanceSeries, formatMetricPercent } from "./etfToolModel.js";

const VIEW_WIDTH = 760;
const VIEW_HEIGHT = 280;
const PAD = { left: 58, right: 18, top: 18, bottom: 34 };
const PLOT_WIDTH = VIEW_WIDTH - PAD.left - PAD.right;
const PLOT_HEIGHT = VIEW_HEIGHT - PAD.top - PAD.bottom;

const props = defineProps({
  items: { type: Array, default: () => [] },
  horizon: { type: String, default: "1y" },
  basis: { type: String, default: "total_return" },
});

const emit = defineEmits(["update:basis"]);

const svgRef = ref(null);
const hoveredDate = ref("");

const chartData = computed(() => buildPerformanceSeries(props.items, {
  horizon: props.horizon,
  basis: props.basis,
}));

watch([() => props.horizon, () => props.basis, () => props.items], () => {
  hoveredDate.value = "";
});

const allDateEntries = computed(() => {
  const byDate = new Map();
  for (const series of chartData.value.series) {
    for (const pt of series.points) {
      if (!byDate.has(pt.date)) byDate.set(pt.date, pt.utc);
    }
  }
  return [...byDate.entries()]
    .sort((a, b) => a[1] - b[1])
    .map(([date, utc]) => ({ date, utc }));
});

const timeDomain = computed(() => {
  const entries = allDateEntries.value;
  if (!entries.length) return { minUtc: 0, maxUtc: 1 };
  const minUtc = entries[0].utc;
  const maxUtc = entries[entries.length - 1].utc;
  return { minUtc, maxUtc: maxUtc > minUtc ? maxUtc : minUtc + 86_400_000 };
});

function mapX(utc) {
  const { minUtc, maxUtc } = timeDomain.value;
  return PAD.left + ((utc - minUtc) / (maxUtc - minUtc)) * PLOT_WIDTH;
}

function mapY(pct) {
  const { minPct, maxPct } = chartData.value;
  const span = Math.max(1e-6, maxPct - minPct);
  return PAD.top + ((maxPct - pct) / span) * PLOT_HEIGHT;
}

const zeroY = computed(() => {
  const { minPct, maxPct } = chartData.value;
  if (minPct > 0 || maxPct < 0) return null;
  return mapY(0);
});

const yTicks = computed(() => {
  const { minPct, maxPct } = chartData.value;
  const count = 4;
  const step = (maxPct - minPct) / count;
  const ticks = [];
  for (let i = 0; i <= count; i += 1) {
    const value = minPct + step * i;
    const rounded = Math.abs(value) < 0.05 ? 0 : value;
    const normalizedValue = Object.is(rounded, -0) || rounded === 0 ? 0 : rounded;
    ticks.push({
      value: normalizedValue.toFixed(2),
      y: mapY(value),
      label: formatMetricPercent(value, 0),
    });
  }
  return ticks;
});

const xTicks = computed(() => {
  const entries = allDateEntries.value;
  if (!entries.length) return [];
  const indices = [...new Set([
    0,
    Math.floor((entries.length - 1) * 0.33),
    Math.floor((entries.length - 1) * 0.66),
    entries.length - 1,
  ])];
  return indices.map((idx, pos) => {
    const entry = entries[idx];
    const anchor = pos === 0 ? "start" : pos === indices.length - 1 ? "end" : "middle";
    return {
      date: entry.date,
      x: mapX(entry.utc),
      anchor,
      label: entry.date.slice(0, 7),
    };
  });
});

const plottedPaths = computed(() => chartData.value.series.map((series) => {
  const path = series.points
    .map((pt, index) => `${index === 0 ? "M" : "L"}${mapX(pt.utc).toFixed(1)},${mapY(pt.returnPct).toFixed(1)}`)
    .join(" ");
  return {
    etf_id: series.etf_id,
    color: series.color,
    path,
  };
}));

const activeDateEntry = computed(() => {
  const entries = allDateEntries.value;
  if (!entries.length) return null;
  if (hoveredDate.value) {
    return entries.find((item) => item.date === hoveredDate.value) || entries[entries.length - 1];
  }
  return entries[entries.length - 1];
});

const activeCursorX = computed(() => {
  if (!hoveredDate.value || !activeDateEntry.value) return null;
  return mapX(activeDateEntry.value.utc);
});

const activeDots = computed(() => {
  const target = activeDateEntry.value;
  if (!target) return [];
  return chartData.value.series
    .map((series) => {
      let matched = null;
      for (const pt of series.points) {
        if (pt.utc <= target.utc) matched = pt;
        else break;
      }
      if (!matched) return null;
      return {
        etf_id: series.etf_id,
        color: series.color,
        x: mapX(matched.utc),
        y: mapY(matched.returnPct),
        returnPct: matched.returnPct,
        rawValue: matched.rawValue,
        date: matched.date,
      };
    })
    .filter(Boolean);
});

const activeReadout = computed(() => {
  const target = activeDateEntry.value;
  if (!target || !activeDots.value.length) return null;
  return {
    date: target.date,
    entries: activeDots.value,
  };
});

const canSwitchToPriceBasis = computed(() => (
  props.basis === "total_return"
  && chartData.value.excluded.some((item) => item.reason === "missing_total_return")
));

const emptyHeadline = computed(() => (
  canSwitchToPriceBasis.value
    ? "所選標的部分缺少完整含息總報酬序列"
    : "目前期間尚無足夠的週資料點可繪製曲線"
));

const emptyDetail = computed(() => (
  canSwitchToPriceBasis.value
    ? "依口徑規範不會以價格報酬冒充含息總報酬；可切換為「價格報酬（未含息）」檢視走勢。"
    : "請改選較長期間、切換報酬基礎，或挑選歷史較完整的 ETF。"
));

const chartAriaLabel = computed(() => {
  const ids = chartData.value.series.map((series) => series.etf_id).join("、");
  const modeText = props.basis === "total_return" ? "含息總報酬" : "價格報酬";
  return `${ids} ${modeText}累積報酬走勢圖（${chartData.value.commonStartDate || ""} 至 ${chartData.value.endDate || ""}）`;
});

function updateHoverFromClientX(clientX) {
  const svg = svgRef.value;
  const entries = allDateEntries.value;
  if (!svg || !entries.length) return;
  const rect = svg.getBoundingClientRect();
  if (!rect.width) return;
  const svgX = ((clientX - rect.left) / rect.width) * VIEW_WIDTH;
  const clampedRatio = Math.min(1, Math.max(0, (svgX - PAD.left) / PLOT_WIDTH));
  const { minUtc, maxUtc } = timeDomain.value;
  const targetUtc = minUtc + clampedRatio * (maxUtc - minUtc);
  let nearest = entries[0];
  let bestDist = Math.abs(entries[0].utc - targetUtc);
  for (const entry of entries) {
    const dist = Math.abs(entry.utc - targetUtc);
    if (dist < bestDist) {
      bestDist = dist;
      nearest = entry;
    }
  }
  hoveredDate.value = nearest.date;
}

function onPointerMove(event) {
  updateHoverFromClientX(event.clientX);
}

function onTouchMove(event) {
  const touch = event.touches?.[0];
  if (touch) updateHoverFromClientX(touch.clientX);
}

function returnTone(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value)) || Number(value) === 0) return "neutral";
  return Number(value) > 0 ? "positive" : "negative";
}

function excludedReasonLabel(reason) {
  return {
    missing_total_return: "缺完整配息總報酬",
    insufficient_points: "歷史點數不足",
    insufficient_horizon_points: "所選期間點數不足",
    no_overlap: "無重疊區間",
    numeric_overflow: "數值超出範圍",
  }[reason] || "資料不足";
}
</script>

<style scoped>
.etf-perf-curve {
  display: grid;
  gap: 0.65rem;
  min-width: 0;
  max-width: 100%;
}

.etf-perf-curve__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 0.75rem;
  flex-wrap: wrap;
}

.etf-perf-curve__head h3 {
  margin: 0;
  font-size: 0.96rem;
}

.etf-perf-curve__head > div:first-child > span {
  display: block;
  margin-top: 0.18rem;
  color: var(--muted);
  font-size: 0.76rem;
}

.etf-perf-curve__readout {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.4rem 0.7rem;
  padding: 0.32rem 0.6rem;
  border: 1px solid var(--border);
  border-radius: 7px;
  background: var(--panel);
  font-size: 0.76rem;
}

.etf-perf-curve__readout strong {
  color: var(--text);
}

.etf-perf-curve__readout-item {
  display: inline-flex;
  align-items: center;
  gap: 0.28rem;
  color: var(--text-2);
}

.etf-perf-curve__dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 999px;
  flex: 0 0 auto;
}

.etf-perf-curve__notice {
  margin: 0;
  padding: 0.42rem 0.65rem;
  border-radius: 7px;
  background: var(--warn-weak);
  color: var(--text-2);
  font-size: 0.76rem;
}

.etf-perf-curve__canvas {
  width: 100%;
  min-width: 0;
  overflow: hidden;
}

.etf-perf-curve__svg {
  display: block;
  width: 100%;
  max-width: 100%;
  height: auto;
  touch-action: pan-y;
}

.etf-perf-curve__grid line {
  stroke: var(--border);
  stroke-width: 1;
}

.etf-perf-curve__grid text,
.etf-perf-curve__x-axis text {
  fill: var(--muted);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}

.etf-perf-curve__zero {
  stroke: var(--border-strong);
  stroke-width: 1.25;
  stroke-dasharray: 4 3;
}

.etf-perf-curve__line {
  stroke-width: 2.25;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.etf-perf-curve__cursor {
  stroke: var(--muted);
  stroke-width: 1;
  stroke-dasharray: 3 3;
}

.etf-perf-curve__legend {
  display: flex;
  flex-wrap: wrap;
  gap: 0.45rem 0.85rem;
  padding-top: 0.25rem;
  border-top: 1px solid var(--border);
  font-size: 0.78rem;
}

.etf-perf-curve__legend-item {
  display: inline-flex;
  align-items: center;
  gap: 0.32rem;
  min-width: 0;
}

.etf-perf-curve__legend-name {
  max-width: 160px;
  overflow: hidden;
  color: var(--muted);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.etf-perf-curve__excluded {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.35rem;
  color: var(--muted);
  font-size: 0.75rem;
}

.etf-perf-curve__excluded-chip {
  padding: 0.14rem 0.48rem;
  border-radius: 999px;
  background: var(--panel);
  color: var(--text-2);
}

.etf-perf-curve__empty {
  display: grid;
  justify-items: center;
  gap: 0.4rem;
  padding: 1.5rem 1rem;
  border: 1px dashed var(--border);
  border-radius: 8px;
  color: var(--muted);
  text-align: center;
  font-size: 0.82rem;
}

.etf-perf-curve__empty strong {
  color: var(--text);
}

.etf-perf-curve__switch {
  min-height: 36px;
  margin-top: 0.25rem;
  padding: 0.35rem 0.8rem;
  border-radius: 8px;
  font-size: 0.8rem;
}

.num { font-variant-numeric: tabular-nums; }
.positive { color: var(--positive); }
.negative { color: var(--negative); }
.neutral { color: var(--muted); }
</style>
