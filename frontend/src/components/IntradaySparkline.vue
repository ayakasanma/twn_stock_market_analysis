<template>
  <div class="sparkline-wrap" :aria-label="ariaLabel">
    <svg
      v-if="coords.length >= 2"
      class="sparkline-svg"
      :viewBox="`0 0 ${WIDTH} ${HEIGHT}`"
      preserveAspectRatio="none"
      role="img"
      :aria-label="ariaLabel"
    >
      <defs>
        <linearGradient :id="gradId" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" :stop-color="strokeColor" stop-opacity="0.22" />
          <stop offset="100%" :stop-color="strokeColor" stop-opacity="0.01" />
        </linearGradient>
      </defs>
      <line
        v-if="prevY !== null"
        x1="0"
        :x2="WIDTH"
        :y1="prevY"
        :y2="prevY"
        stroke="rgba(100, 116, 139, 0.45)"
        stroke-width="1"
        stroke-dasharray="3 3"
        vector-effect="non-scaling-stroke"
      />
      <path :d="areaPath" :fill="`url(#${gradId})`" />
      <path
        :d="linePath"
        fill="none"
        :stroke="strokeColor"
        stroke-width="1.8"
        stroke-linejoin="round"
        stroke-linecap="round"
        vector-effect="non-scaling-stroke"
      />
    </svg>
    <span
      v-if="lastDotStyle"
      class="sparkline-dot"
      :style="lastDotStyle"
      aria-hidden="true"
    ></span>
    <div v-else-if="coords.length < 2" class="sparkline-empty">尚無 5 分走勢</div>
  </div>
</template>

<script setup>
import { computed } from "vue";

const props = defineProps({
  points: { type: Array, default: () => [] },
  prevClose: { type: Number, default: null },
  ariaLabel: { type: String, default: "盤中走勢迷你圖" },
});

const WIDTH = 220;
const HEIGHT = 56;
const PAD_Y = 5;
const gradId = `spark-grad-${Math.random().toString(36).slice(2, 9)}`;

const closes = computed(() =>
  (props.points || [])
    .map((pt) => Number(pt?.close))
    .filter((v) => Number.isFinite(v) && v > 0),
);

const bounds = computed(() => {
  const vals = [...closes.value];
  if (Number.isFinite(props.prevClose) && props.prevClose > 0) vals.push(props.prevClose);
  if (!vals.length) return { min: 0, max: 1 };
  const min = Math.min(...vals);
  const max = Math.max(...vals);
  const span = max - min || Math.max(max * 0.002, 1);
  return { min: min - span * 0.08, max: max + span * 0.08 };
});

function toY(value) {
  const { min, max } = bounds.value;
  const ratio = (value - min) / (max - min || 1);
  return Math.round((HEIGHT - PAD_Y - ratio * (HEIGHT - PAD_Y * 2)) * 10) / 10;
}

const coords = computed(() => {
  const list = closes.value;
  if (list.length < 2) return [];
  const step = WIDTH / (list.length - 1);
  return list.map((val, idx) => ({
    x: Math.round(idx * step * 10) / 10,
    y: toY(val),
  }));
});

const lastCoord = computed(() => (coords.value.length ? coords.value[coords.value.length - 1] : null));

const prevY = computed(() => {
  if (!Number.isFinite(props.prevClose) || props.prevClose <= 0 || coords.value.length < 2) return null;
  return toY(props.prevClose);
});

const strokeColor = computed(() => {
  const list = closes.value;
  if (!list.length || !Number.isFinite(props.prevClose)) return "#64748b";
  const last = list[list.length - 1];
  if (last > props.prevClose) return "#d92d20";
  if (last < props.prevClose) return "#15803d";
  return "#64748b";
});

const lastDotStyle = computed(() => {
  const pt = lastCoord.value;
  if (!pt) return null;
  return {
    left: `${(pt.x / WIDTH) * 100}%`,
    top: `${(pt.y / HEIGHT) * 100}%`,
    backgroundColor: strokeColor.value,
  };
});

const linePath = computed(() =>
  coords.value.map((pt, i) => `${i === 0 ? "M" : "L"}${pt.x} ${pt.y}`).join(" "),
);

const areaPath = computed(() => {
  if (coords.value.length < 2) return "";
  const first = coords.value[0];
  const last = coords.value[coords.value.length - 1];
  return `${linePath.value} L${last.x} ${HEIGHT} L${first.x} ${HEIGHT} Z`;
});
</script>

<style scoped>
.sparkline-wrap {
  position: relative;
  width: 100%;
  height: 56px;
  display: flex;
  align-items: center;
}
.sparkline-svg {
  width: 100%;
  height: 56px;
  display: block;
}
.sparkline-dot {
  position: absolute;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  transform: translate(-50%, -50%);
  box-shadow: 0 0 0 2px var(--card);
  pointer-events: none;
}
.sparkline-empty {
  width: 100%;
  height: 56px;
  display: grid;
  place-items: center;
  border-radius: 8px;
  background: var(--panel);
  color: var(--muted);
  font-size: 0.75rem;
}
</style>
