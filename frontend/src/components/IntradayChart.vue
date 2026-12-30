<template>
  <div class="intraday-chart-box">
    <div class="chart-toolbar">
      <div class="chart-readout num" aria-live="polite">
        <span class="readout-time">{{ activePoint?.label || "5 分走勢" }}</span>
        <template v-if="activePoint">
          <span>開 <b>{{ formatPrice(activePoint.open) }}</b></span>
          <span>高 <b>{{ formatPrice(activePoint.high) }}</b></span>
          <span>低 <b>{{ formatPrice(activePoint.low) }}</b></span>
          <span>收 <b :class="closeTone(activePoint.close)">{{ formatPrice(activePoint.close) }}</b></span>
          <span v-if="activePoint.volume_lots != null">量 <b>{{ formatLots(activePoint.volume_lots) }}</b></span>
        </template>
      </div>
      <div class="chart-legend">
        <span v-if="prevClose != null" class="legend-item" :title="`昨收 ${formatPrice(prevClose)}`"><i class="swatch swatch-prev"></i>昨收</span>
        <span v-if="vwap != null" class="legend-item" :title="`VWAP ${formatPrice(vwap)}`"><i class="swatch swatch-vwap"></i>VWAP</span>
        <span v-if="hasActionableBuyRange" class="legend-item"><i class="swatch swatch-buy"></i>買點區間</span>
        <span v-if="hasActionableStop" class="legend-item"><i class="swatch swatch-stop"></i>停損</span>
      </div>
    </div>

    <div v-if="loading && !sortedPoints.length" class="chart-state">載入 5 分鐘走勢中…</div>
    <div v-else-if="error && !sortedPoints.length" class="chart-state chart-state-error">{{ error }}</div>
    <div v-else-if="!sortedPoints.length" class="chart-state">{{ emptyMessage || "暫無 5 分鐘走勢資料。" }}</div>
    <div v-show="sortedPoints.length > 0" ref="chartEl" class="chart-canvas" :style="{ height: `${height}px` }"></div>
  </div>
</template>

<script setup>
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import { ColorType, LineStyle, createChart } from "lightweight-charts";
import { formatLots, formatPrice, twToneClass } from "../utils/intradayBoard";

const props = defineProps({
  points: { type: Array, default: () => [] },
  prevClose: { type: Number, default: null },
  vwap: { type: Number, default: null },
  strategyStatus: { type: Object, default: null },
  loading: { type: Boolean, default: false },
  error: { type: String, default: "" },
  emptyMessage: { type: String, default: "" },
  height: { type: Number, default: 296 },
});

const hasActionableBuyRange = computed(() =>
  Array.isArray(props.strategyStatus?.buyRange) && props.strategyStatus.buyRange.length === 2,
);
const hasActionableStop = computed(() =>
  hasActionableBuyRange.value && Number.isFinite(props.strategyStatus?.riskStop) && props.strategyStatus.riskStop > 0,
);

const chartEl = ref(null);
const hoveredPoint = ref(null);
let chart = null;
let areaSeries = null;
let volumeSeries = null;
let resizeObserver = null;
let pointMap = new Map();

const TAIPEI_HM = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Taipei",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

function formatTaipeiEpoch(timeValue) {
  const seconds = typeof timeValue === "number" ? timeValue : Number(timeValue);
  if (!Number.isFinite(seconds)) return "";
  return TAIPEI_HM.format(new Date(seconds * 1000));
}

function finitePositive(value) {
  if (value === null || value === undefined || typeof value === "boolean") return null;
  if (typeof value === "string" && !value.trim()) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}

function finiteNonNegative(value) {
  if (value === null || value === undefined || typeof value === "boolean") return null;
  if (typeof value === "string" && !value.trim()) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : null;
}

const sortedPoints = computed(() => {
  const seen = new Set();
  const list = [];
  for (const pt of props.points || []) {
    const rawTime = finitePositive(pt?.time);
    const c = finitePositive(pt?.close);
    if (rawTime === null || c === null) continue;
    const t = Math.trunc(rawTime);
    if (t <= 0 || seen.has(t)) continue;
    seen.add(t);
    list.push({
      time: t,
      label: pt.label || formatTaipeiEpoch(t),
      open: finitePositive(pt.open) ?? c,
      high: finitePositive(pt.high) ?? c,
      low: finitePositive(pt.low) ?? c,
      close: c,
      volume_lots: finiteNonNegative(pt.volume_lots) ?? 0,
    });
  }
  list.sort((a, b) => a.time - b.time);
  return list;
});

const activePoint = computed(() => hoveredPoint.value || sortedPoints.value[sortedPoints.value.length - 1] || null);

function closeTone(price) {
  if (props.prevClose == null || price == null) return "tw-flat";
  return twToneClass(price - props.prevClose);
}

function destroyChart() {
  if (resizeObserver) {
    resizeObserver.disconnect();
    resizeObserver = null;
  }
  if (chart) {
    chart.remove();
    chart = null;
  }
  areaSeries = null;
  volumeSeries = null;
}

function renderChart() {
  destroyChart();
  hoveredPoint.value = null;
  const el = chartEl.value;
  const list = sortedPoints.value;
  if (!el || !list.length) return;

  pointMap = new Map(list.map((pt) => [pt.time, pt]));
  const lastClose = list[list.length - 1].close;
  const isUp = props.prevClose != null ? lastClose >= props.prevClose : true;
  const isFlat = props.prevClose != null && Math.abs(lastClose - props.prevClose) < 1e-6;
  const lineColor = isFlat ? "#64748b" : (isUp ? "#d92d20" : "#15803d");
  const topColor = isFlat
    ? "rgba(100, 116, 139, 0.16)"
    : (isUp ? "rgba(217, 45, 32, 0.18)" : "rgba(21, 128, 61, 0.18)");
  const bottomColor = isFlat
    ? "rgba(100, 116, 139, 0.0)"
    : (isUp ? "rgba(217, 45, 32, 0.01)" : "rgba(21, 128, 61, 0.01)");

  const width = Math.max(240, el.clientWidth || 560);
  chart = createChart(el, {
    width,
    height: props.height,
    layout: {
      background: { type: ColorType.Solid, color: "#ffffff" },
      textColor: "#48484d",
      fontFamily: '-apple-system, BlinkMacSystemFont, "SF Pro TC", "Noto Sans TC", sans-serif',
      fontSize: 11,
    },
    grid: {
      vertLines: { color: "rgba(60, 60, 67, 0.06)" },
      horzLines: { color: "rgba(60, 60, 67, 0.08)" },
    },
    rightPriceScale: {
      borderColor: "rgba(60, 60, 67, 0.12)",
      scaleMargins: { top: 0.15, bottom: 0.26 },
    },
    timeScale: {
      borderColor: "rgba(60, 60, 67, 0.12)",
      timeVisible: true,
      secondsVisible: false,
      rightOffset: 2,
      tickMarkFormatter: (t) => formatTaipeiEpoch(t),
    },
    localization: {
      timeFormatter: (t) => `${formatTaipeiEpoch(t)} 台北`,
    },
    crosshair: {
      vertLine: { color: "rgba(0, 113, 227, 0.35)", width: 1, style: LineStyle.Dashed },
      horzLine: { color: "rgba(0, 113, 227, 0.35)", width: 1, style: LineStyle.Dashed },
    },
    handleScroll: { mouseWheel: false, pressedMouseMove: true },
    handleScale: { mouseWheel: false, pinch: true },
  });

  areaSeries = chart.addAreaSeries({
    lineColor,
    topColor,
    bottomColor,
    lineWidth: 2,
    priceLineVisible: true,
    lastValueVisible: true,
  });
  areaSeries.setData(list.map((pt) => ({ time: pt.time, value: pt.close })));

  if (Number.isFinite(props.prevClose) && props.prevClose > 0) {
    areaSeries.createPriceLine({
      price: props.prevClose,
      color: "#64748b",
      lineWidth: 1,
      lineStyle: LineStyle.Dashed,
      axisLabelVisible: true,
      title: "昨收",
    });
  }

  if (Number.isFinite(props.vwap) && props.vwap > 0) {
    areaSeries.createPriceLine({
      price: props.vwap,
      color: "#0071e3",
      lineWidth: 1,
      lineStyle: LineStyle.Dashed,
      axisLabelVisible: true,
      title: "VWAP",
    });
  }

  // Only draw strategy reference price lines when evidence_gate.actionable === true (enforced upstream).
  if (Array.isArray(props.strategyStatus?.buyRange) && props.strategyStatus.buyRange.length === 2) {
    const [buyLow, buyHigh] = props.strategyStatus.buyRange;
    areaSeries.createPriceLine({
      price: buyHigh,
      color: "#0f766e",
      lineWidth: 1,
      lineStyle: LineStyle.Dotted,
      axisLabelVisible: true,
      title: "買點上緣",
    });
    if (Math.abs(buyHigh - buyLow) > 1e-4) {
      areaSeries.createPriceLine({
        price: buyLow,
        color: "#0f766e",
        lineWidth: 1,
        lineStyle: LineStyle.Dotted,
        axisLabelVisible: true,
        title: "買點下緣",
      });
    }
    if (Number.isFinite(props.strategyStatus.riskStop) && props.strategyStatus.riskStop > 0) {
      areaSeries.createPriceLine({
        price: props.strategyStatus.riskStop,
        color: "#b91c1c",
        lineWidth: 1,
        lineStyle: LineStyle.Dotted,
        axisLabelVisible: true,
        title: "風險停損",
      });
    }
  }

  const hasVolume = list.some((pt) => pt.volume_lots > 0);
  if (hasVolume) {
    volumeSeries = chart.addHistogramSeries({
      priceFormat: { type: "volume" },
      priceScaleId: "vol",
    });
    chart.priceScale("vol").applyOptions({
      scaleMargins: { top: 0.78, bottom: 0 },
    });
    volumeSeries.setData(
      list.map((pt) => ({
        time: pt.time,
        value: pt.volume_lots,
        color: pt.close >= pt.open ? "rgba(217, 45, 32, 0.28)" : "rgba(21, 128, 61, 0.28)",
      })),
    );
  }

  chart.timeScale().fitContent();
  if (list.length > 1) {
    chart.timeScale().setVisibleLogicalRange({ from: -1.8, to: list.length + 0.8 });
  }

  chart.subscribeCrosshairMove((param) => {
    if (!param || !param.time) {
      hoveredPoint.value = null;
      return;
    }
    const pt = pointMap.get(Number(param.time));
    hoveredPoint.value = pt || null;
  });

  if (typeof ResizeObserver !== "undefined") {
    resizeObserver = new ResizeObserver((entries) => {
      const w = entries[0]?.contentRect?.width;
      if (chart && w && w > 120) {
        chart.applyOptions({ width: Math.floor(w) });
      }
    });
    resizeObserver.observe(el);
  }
}

watch(
  () => [props.points, props.prevClose, props.vwap, props.strategyStatus],
  async () => {
    await nextTick();
    renderChart();
  },
  { deep: false },
);

onMounted(async () => {
  await nextTick();
  renderChart();
});

onUnmounted(destroyChart);
</script>

<style scoped>
.intraday-chart-box {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 0.45rem;
}
.chart-toolbar {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 0.45rem 0.85rem;
  font-size: 0.78rem;
  color: var(--text-2);
}
.chart-readout {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.55rem;
  font-variant-numeric: tabular-nums;
}
.readout-time {
  padding: 0.14rem 0.45rem;
  border-radius: 6px;
  background: var(--panel);
  color: var(--text);
  font-weight: 700;
}
.chart-readout b {
  font-weight: 600;
  color: var(--text);
}
.chart-readout b.tw-up { color: #d92d20; }
.chart-readout b.tw-down { color: #15803d; }
.chart-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 0.65rem;
  color: var(--muted);
  font-size: 0.75rem;
  font-variant-numeric: tabular-nums;
}
.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 0.3rem;
}
.swatch {
  display: inline-block;
  width: 12px;
  height: 0;
  border-top: 2px dashed;
}
.swatch-prev { border-color: #64748b; }
.swatch-vwap { border-color: #0071e3; }
.swatch-buy { border-color: #0f766e; border-top-style: dotted; }
.swatch-stop { border-color: #b91c1c; border-top-style: dotted; }
.chart-canvas {
  width: 100%;
  border: 1px solid var(--border);
  border-radius: 12px;
  overflow: hidden;
  background: #ffffff;
}
.chart-state {
  min-height: 220px;
  display: grid;
  place-items: center;
  padding: 1rem;
  border: 1px dashed var(--border-strong);
  border-radius: 12px;
  background: var(--panel);
  color: var(--muted);
  font-size: 0.82rem;
  text-align: center;
}
.chart-state-error {
  color: #b91c1c;
}
</style>
