<template>
  <div class="valuation-charts">
    <section class="river-card" aria-label="歷史本益比河流圖">
      <div class="river-head">
        <div class="river-title-block">
          <h4>歷史本益比河流圖</h4>
          <span class="river-sub num">
            <template v-if="riverModel.status === 'ready'">
              近 {{ riverModel.validPointCount }} 個月（{{ riverModel.points[0]?.ym }}～{{ riverModel.points[riverModel.points.length - 1]?.ym }}）
              <template v-if="riverModel.skippedCount > 0">· 略過 {{ riverModel.skippedCount }} 月負／缺值</template>
            </template>
            <template v-else-if="riverModel.isPs">同業 P/S 模式</template>
            <template v-else-if="riverModel.isPb">P/B 主估值模式</template>
            <template v-else>歷史區間</template>
          </span>
        </div>
        <div v-if="riverModel.status === 'ready'" class="river-mode-switch" role="group" aria-label="河流圖顯示模式">
          <button
            type="button"
            :class="{ active: mode === 'river' }"
            :aria-pressed="mode === 'river'"
            @click="mode = 'river'"
          >
            河流圖
          </button>
          <button
            type="button"
            :class="{ active: mode === 'pe_trend' }"
            :aria-pressed="mode === 'pe_trend'"
            @click="mode = 'pe_trend'"
          >
            歷史本益比走勢
          </button>
        </div>
      </div>

      <div v-if="riverModel.status === 'ready' && activePoint" class="river-readout num">
        <strong>{{ activePoint.ym }}</strong>
        <span>月均價 <b>{{ formatDynamicPrice(activePoint.close_avg) }}</b></span>
        <span>TTM EPS <b>{{ formatFixed(activePoint.ttm_eps, 2) }}</b></span>
        <span>本益比 <b>{{ formatPe(activePoint.pe, 1) }}</b></span>
        <em class="readout-tier" :class="tierClass(activePoint.tier)">{{ activePoint.tier }}</em>
      </div>

      <div v-if="riverModel.status !== 'ready'" class="river-empty" role="status">
        <strong>{{ riverModel.emptyTitle }}</strong>
        <span>{{ riverModel.emptyReason }}</span>
      </div>

      <template v-else>
        <div class="river-svg-wrap">
          <svg
            ref="riverSvgRef"
            class="river-svg"
            :viewBox="`0 0 ${riverModel.width} ${riverModel.height}`"
            preserveAspectRatio="xMidYMid meet"
            role="img"
            :aria-label="riverAriaLabel"
            @mousemove="onRiverPointerMove"
            @mouseleave="hoveredIndex = -1"
            @touchmove.passive="onRiverTouchMove"
            @touchend="hoveredIndex = -1"
          >
            <g class="river-grid">
              <line
                v-for="tick in riverModel.yTicks"
                :key="`ry-${tick.value}`"
                :x1="riverModel.pad.left"
                :x2="riverModel.width - riverModel.pad.right"
                :y1="tick.y"
                :y2="tick.y"
              />
              <text
                v-for="tick in riverModel.yTicks"
                :key="`ryl-${tick.value}`"
                :x="riverModel.pad.left - 6"
                :y="tick.y + 3.5"
                text-anchor="end"
              >
                {{ tick.label }}
              </text>
            </g>

            <!-- Time-varying 6-band river polygons -->
            <template v-if="mode === 'river'">
              <g class="river-bands">
                <path
                  v-for="band in riverModel.bands"
                  :key="`band-fill-${band.index}`"
                  :d="band.fillPath"
                  :fill="band.color"
                  fill-opacity="0.22"
                />
                <path
                  v-for="band in riverModel.bands"
                  :key="`band-line-${band.index}`"
                  :d="band.upperLinePath"
                  :stroke="band.color"
                  stroke-width="1"
                  stroke-opacity="0.65"
                  fill="none"
                />
              </g>
              <path
                class="river-price-line"
                :d="riverModel.pricePath"
                fill="none"
              />
            </template>

            <!-- Historical PE trend mode -->
            <template v-else>
              <g class="river-bands">
                <rect
                  v-for="band in riverModel.bands"
                  :key="`pe-band-${band.index}`"
                  :x="riverModel.pad.left"
                  :y="band.y"
                  :width="riverModel.width - riverModel.pad.left - riverModel.pad.right"
                  :height="band.height"
                  :fill="band.color"
                  fill-opacity="0.16"
                />
              </g>
              <g class="river-anchors">
                <line
                  v-for="anchor in riverModel.anchorLines"
                  :key="`anchor-${anchor.index}`"
                  :x1="riverModel.pad.left"
                  :x2="riverModel.width - riverModel.pad.right"
                  :y1="anchor.y"
                  :y2="anchor.y"
                />
                <text
                  v-for="anchor in riverModel.anchorLines"
                  :key="`anchor-lbl-${anchor.index}`"
                  :x="riverModel.width - riverModel.pad.right - 2"
                  :y="anchor.y - 3"
                  text-anchor="end"
                >
                  {{ anchor.label }}
                </text>
              </g>
              <path
                class="river-pe-line"
                :d="riverModel.pePath"
                fill="none"
              />
            </template>

            <g class="river-x-axis">
              <text
                v-for="tick in riverModel.xTicks"
                :key="`rx-${tick.ym}`"
                :x="tick.x"
                :y="riverModel.height - 8"
                :text-anchor="tick.anchor"
              >
                {{ tick.label }}
              </text>
            </g>

            <line
              v-if="activePoint"
              class="river-cursor"
              :x1="activePoint.x"
              :x2="activePoint.x"
              :y1="riverModel.pad.top"
              :y2="riverModel.height - riverModel.pad.bottom"
            />
            <circle
              v-if="activePoint"
              class="river-dot"
              :cx="activePoint.x"
              :cy="activePoint.y"
              r="4.2"
            />

            <rect
              :x="riverModel.pad.left"
              :y="riverModel.pad.top"
              :width="Math.max(1, riverModel.width - riverModel.pad.left - riverModel.pad.right)"
              :height="Math.max(1, riverModel.height - riverModel.pad.top - riverModel.pad.bottom)"
              fill="transparent"
            />
          </svg>
        </div>

        <div class="river-legend">
          <span v-for="band in riverModel.bands" :key="`leg-${band.index}`" class="river-legend-item">
            <i :style="{ backgroundColor: band.color }"></i>
            <span>{{ band.tier }}</span>
          </span>
        </div>
      </template>
    </section>

    <section class="revenue-sparkline-box" aria-label="近 12 個月營收 YoY 趨勢">
      <div class="sparkline-head">
        <h4>近 12 個月營收 YoY 趨勢</h4>
        <div v-if="sparklineModel.status === 'ready'" class="sparkline-readout num">
          <template v-if="activeRevBar">
            <span>{{ activeRevBar.ym }}</span>
            <b :class="barToneClass(activeRevBar.yoy_pct)">{{ formatSignedPercent(activeRevBar.yoy_pct, 1) }}</b>
          </template>
          <span class="sparkline-avg">均值 {{ formatSignedPercent(sparklineModel.avgYoy, 1) }}</span>
        </div>
      </div>

      <div v-if="sparklineModel.status !== 'ready'" class="sparkline-empty" role="status">
        {{ sparklineModel.emptyReason }}
      </div>

      <div v-else class="sparkline-svg-wrap">
        <svg
          ref="sparkSvgRef"
          class="sparkline-svg"
          :viewBox="`0 0 ${sparklineModel.width} ${sparklineModel.height}`"
          preserveAspectRatio="xMidYMid meet"
          role="img"
          aria-label="近 12 個月營收年增率柱狀圖"
          @mousemove="onSparkPointerMove"
          @mouseleave="hoveredRevIndex = -1"
          @touchmove.passive="onSparkTouchMove"
          @touchend="hoveredRevIndex = -1"
        >
          <g class="spark-grid">
            <text
              v-for="tick in sparklineModel.yTicks"
              :key="`sy-${tick.value}`"
              :x="sparklineModel.pad.left - 5"
              :y="tick.y + 3"
              text-anchor="end"
            >
              {{ tick.label }}
            </text>
          </g>
          <line
            class="spark-zero"
            :x1="sparklineModel.pad.left"
            :x2="sparklineModel.width - sparklineModel.pad.right"
            :y1="sparklineModel.zeroY"
            :y2="sparklineModel.zeroY"
          />
          <g class="spark-bars">
            <rect
              v-for="bar in sparklineModel.bars"
              :key="`rev-${bar.ym}`"
              v-show="bar.hasYoy"
              :x="bar.x"
              :y="bar.y"
              :width="bar.width"
              :height="bar.height"
              rx="2"
              :class="[`is-${bar.tone}`, { 'is-active': activeRevBar && activeRevBar.index === bar.index }]"
            >
              <title>{{ bar.ym }}：YoY {{ formatSignedPercent(bar.yoy_pct, 1) }}</title>
            </rect>
          </g>
          <g class="spark-x-axis">
            <text
              v-for="tick in sparklineModel.xTicks"
              :key="`sx-${tick.ym}`"
              :x="tick.x"
              :y="sparklineModel.height - 5"
              :text-anchor="tick.anchor"
            >
              {{ tick.label }}
            </text>
          </g>
        </svg>
      </div>
    </section>
  </div>
</template>

<script setup>
import { computed, ref, watch } from "vue";
import {
  buildPeRiverChartModel,
  buildRevenueSparklineModel,
  findNearestPointIndex,
  formatDynamicPrice,
  formatFixed,
  formatPe,
  formatSignedPercent,
  valuationFinite,
} from "../../models/valuationModel.js";

const props = defineProps({
  detail: { type: Object, default: null },
  activeScenario: { type: Object, default: null },
});

const mode = ref("river");
const hoveredIndex = ref(-1);
const hoveredRevIndex = ref(-1);
const riverSvgRef = ref(null);
const sparkSvgRef = ref(null);

watch(
  () => props.detail?.stock_id,
  () => {
    hoveredIndex.value = -1;
    hoveredRevIndex.value = -1;
  },
);

const riverModel = computed(() =>
  buildPeRiverChartModel(props.detail, {
    width: 640,
    height: 248,
    mode: mode.value,
    activeScenario: props.activeScenario,
  }),
);

const sparklineModel = computed(() =>
  buildRevenueSparklineModel(props.detail?.revenue_history, {
    width: 420,
    height: 96,
  }),
);

const activePoint = computed(() => {
  const pts = riverModel.value.points;
  if (!pts.length) return null;
  if (hoveredIndex.value >= 0 && hoveredIndex.value < pts.length) {
    return pts[hoveredIndex.value];
  }
  return pts[pts.length - 1];
});

const activeRevBar = computed(() => {
  const bars = sparklineModel.value.bars;
  if (!bars.length) return null;
  if (hoveredRevIndex.value >= 0 && hoveredRevIndex.value < bars.length) {
    return bars[hoveredRevIndex.value];
  }
  for (let i = bars.length - 1; i >= 0; i -= 1) {
    if (bars[i].hasYoy) return bars[i];
  }
  return bars[bars.length - 1];
});

const riverAriaLabel = computed(() => {
  const sid = props.detail?.stock_id || "";
  const title = mode.value === "river" ? "歷史本益比河流圖" : "歷史本益比走勢圖";
  return `${sid} ${title}`;
});

function updateRiverHover(clientX) {
  const svg = riverSvgRef.value;
  if (!svg || !riverModel.value.points.length) return;
  const rect = svg.getBoundingClientRect();
  if (!rect.width) return;
  const svgX = ((clientX - rect.left) / rect.width) * riverModel.value.width;
  hoveredIndex.value = findNearestPointIndex(riverModel.value.points, svgX);
}

function onRiverPointerMove(event) {
  updateRiverHover(event.clientX);
}

function onRiverTouchMove(event) {
  const touch = event.touches?.[0];
  if (touch) updateRiverHover(touch.clientX);
}

function updateSparkHover(clientX) {
  const svg = sparkSvgRef.value;
  const bars = sparklineModel.value.bars;
  if (!svg || !bars.length) return;
  const rect = svg.getBoundingClientRect();
  if (!rect.width) return;
  const svgX = ((clientX - rect.left) / rect.width) * sparklineModel.value.width;
  let bestIdx = 0;
  let bestDist = Math.abs(bars[0].centerX - svgX);
  for (let i = 1; i < bars.length; i += 1) {
    const dist = Math.abs(bars[i].centerX - svgX);
    if (dist < bestDist) {
      bestDist = dist;
      bestIdx = i;
    }
  }
  hoveredRevIndex.value = bestIdx;
}

function onSparkPointerMove(event) {
  updateSparkHover(event.clientX);
}

function onSparkTouchMove(event) {
  const touch = event.touches?.[0];
  if (touch) updateSparkHover(touch.clientX);
}

function barToneClass(val) {
  const n = valuationFinite(val);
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
.valuation-charts {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.75rem;
  min-width: 0;
  max-width: 100%;
  margin: 0.85rem 0;
}

.river-card,
.revenue-sparkline-box {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 0.75rem 0.8rem;
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
}

.river-head,
.sparkline-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 0.5rem;
  flex-wrap: wrap;
}

.river-title-block h4,
.sparkline-head h4 {
  margin: 0;
  font-size: 0.9rem;
  color: var(--text);
}

.river-sub {
  display: block;
  margin-top: 0.12rem;
  color: var(--muted);
  font-size: 0.73rem;
}

.river-mode-switch {
  display: inline-flex;
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow: hidden;
  background: var(--card);
}

.river-mode-switch button {
  border: 0;
  border-radius: 0;
  background: transparent;
  color: var(--text-2);
  padding: 0.24rem 0.55rem;
  font-size: 0.74rem;
  font-weight: 600;
  cursor: pointer;
  box-shadow: none;
}

.river-mode-switch button.active {
  background: var(--accent);
  color: #fff;
}

.river-readout {
  display: flex;
  align-items: center;
  gap: 0.45rem 0.7rem;
  flex-wrap: wrap;
  margin-top: 0.5rem;
  padding: 0.35rem 0.55rem;
  border-radius: 6px;
  background: var(--card);
  border: 1px solid var(--border);
  font-size: 0.74rem;
  color: var(--text-2);
}

.river-readout strong {
  color: var(--text);
}

.river-readout b {
  color: var(--text);
  font-weight: 700;
}

.readout-tier {
  font-style: normal;
  padding: 0.08rem 0.4rem;
  border-radius: 5px;
  font-size: 0.7rem;
  font-weight: 700;
}

.river-empty,
.sparkline-empty {
  margin-top: 0.5rem;
  padding: 0.65rem 0.75rem;
  border-radius: 6px;
  border: 1px dashed var(--border-strong);
  background: var(--card);
  color: var(--text-2);
  font-size: 0.8rem;
  line-height: 1.45;
}

.river-empty strong {
  display: block;
  color: var(--text);
  margin-bottom: 0.2rem;
}

.river-svg-wrap,
.sparkline-svg-wrap {
  margin-top: 0.5rem;
  width: 100%;
  max-width: 100%;
  min-width: 0;
  overflow: hidden;
}

.river-svg {
  display: block;
  width: 100%;
  max-width: 100%;
  height: auto;
  min-height: 175px;
  touch-action: pan-y;
}

.sparkline-svg {
  display: block;
  width: 100%;
  max-width: 100%;
  height: auto;
  min-height: 72px;
  touch-action: pan-y;
}

.river-grid line {
  stroke: var(--border);
  stroke-width: 1;
}

.river-grid text,
.river-x-axis text,
.spark-grid text,
.spark-x-axis text {
  fill: var(--muted);
  font-size: 10px;
  font-variant-numeric: tabular-nums;
}

.river-anchors line {
  stroke: var(--border-strong);
  stroke-dasharray: 3 3;
  stroke-width: 1;
}

.river-anchors text {
  fill: var(--text-2);
  font-size: 9.5px;
  font-variant-numeric: tabular-nums;
}

.river-price-line {
  stroke: #111827;
  stroke-width: 2.2;
  stroke-linejoin: round;
  stroke-linecap: round;
}

.river-pe-line {
  stroke: var(--accent);
  stroke-width: 2.2;
  stroke-linejoin: round;
  stroke-linecap: round;
}

.river-cursor {
  stroke: var(--text-2);
  stroke-width: 1;
  stroke-dasharray: 3 2;
}

.river-dot {
  fill: var(--accent);
  stroke: var(--card);
  stroke-width: 2;
}

.river-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem 0.65rem;
  margin-top: 0.45rem;
  font-size: 0.72rem;
  color: var(--text-2);
}

.river-legend-item {
  display: inline-flex;
  align-items: center;
  gap: 0.28rem;
}

.river-legend-item i {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 2px;
}

.sparkline-readout {
  display: inline-flex;
  align-items: center;
  gap: 0.45rem;
  flex-wrap: wrap;
  font-size: 0.75rem;
  color: var(--text-2);
}

.sparkline-avg {
  color: var(--muted);
}

.spark-zero {
  stroke: var(--border-strong);
  stroke-width: 1;
}

.spark-bars rect.is-positive {
  fill: var(--positive);
  fill-opacity: 0.78;
}

.spark-bars rect.is-negative {
  fill: var(--negative);
  fill-opacity: 0.78;
}

.spark-bars rect.is-neutral {
  fill: var(--muted);
  fill-opacity: 0.6;
}

.spark-bars rect.is-active {
  fill-opacity: 1;
  stroke: var(--text);
  stroke-width: 1;
}

.num {
  font-variant-numeric: tabular-nums;
}

.positive {
  color: var(--positive);
}

.negative {
  color: var(--negative);
}

.tier-special { color: #0b6e3b; background: rgba(31, 138, 76, 0.12); }
.tier-cheap { color: #2f7d32; background: rgba(85, 169, 94, 0.14); }
.tier-fair { color: #6f7729; background: rgba(121, 139, 61, 0.16); }
.tier-high { color: #9a5d00; background: rgba(183, 121, 31, 0.14); }
.tier-expensive { color: #a13d44; background: rgba(180, 83, 90, 0.14); }
.tier-crazy { color: #7a2f68; background: rgba(143, 58, 120, 0.14); }
.tier-unknown { color: var(--muted); background: var(--panel); }
</style>
