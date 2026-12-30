<template>
  <VueFlow
    class="industry-flow"
    :nodes="graphNodes"
    :edges="graphEdges"
    :fit-view-on-init="true"
    :min-zoom="0.25"
    :max-zoom="1.6"
    @node-click="onNodeClick"
    @edge-click="onEdgeClick"
  >
    <Background pattern-color="#d8d8de" :gap="24" />
    <Controls position="bottom-left" />
    <template #node-default="{ data }">
      <div
        :class="['segment-node', mapMode === 'structure' ? stageClass(data.segment.stage) : 'capital-node', { selected: data.segment.id === selectedSegmentId }]"
        :style="mapMode === 'capital' ? nodeFlowStyle(data.segment) : undefined"
      >
        <span>{{ data.segment.stage }}</span>
        <strong>{{ data.segment.name }}</strong>
        <small v-if="mapMode === 'structure'">{{ structureMeta(data.segment) }}</small>
        <small v-else>{{ capitalMeta(data.segment) }}</small>
        <em v-if="mapMode === 'capital'" :class="['num', tone(data.segment.capital_flow?.institutional_net_million)]">{{ money(data.segment.capital_flow?.institutional_net_million) }}</em>
        <em v-else :class="['signal-badge', signalClass(data.segment.signal?.direction)]">{{ signalLabel(data.segment.signal?.direction) }}</em>
      </div>
    </template>
  </VueFlow>
</template>

<script setup>
import { computed, nextTick, watch } from "vue";
import dagre from "@dagrejs/dagre";
import { MarkerType, VueFlow, useVueFlow } from "@vue-flow/core";
import { Background } from "@vue-flow/background";
import { Controls } from "@vue-flow/controls";
import "@vue-flow/core/dist/style.css";
import "@vue-flow/core/dist/theme-default.css";
import "@vue-flow/controls/dist/style.css";
import { segmentDisplayStockCount } from "../utils/industryMapFilter";

const props = defineProps({
  segments: { type: Array, default: () => [] },
  relations: { type: Array, default: () => [] },
  segmentIndex: { type: Object, default: () => ({}) },
  mapMode: { type: String, default: "structure" },
  selectedSegmentId: { type: String, default: "" },
});

const emit = defineEmits(["select-segment", "select-edge"]);
const { fitView } = useVueFlow();

function freshEvents(segment) {
  return (segment?.events || []).filter((event) => !event.is_stale);
}

function layoutGraph(nodes, edges) {
  const graph = new dagre.graphlib.Graph().setDefaultEdgeLabel(() => ({}));
  graph.setGraph({ rankdir: "LR", ranksep: 108, nodesep: 40, marginx: 30, marginy: 30 });
  nodes.forEach((node) => graph.setNode(node.id, { width: 196, height: 98 }));
  edges.forEach((edge) => graph.setEdge(edge.source, edge.target));
  dagre.layout(graph);
  return nodes.map((node) => {
    const position = graph.node(node.id);
    return { ...node, position: { x: position.x - 98, y: position.y - 49 } };
  });
}

const graphEdges = computed(() => (props.relations || []).map((relation) => {
  const event = freshEvents(props.segmentIndex[relation.source])[0];
  const stroke = event?.direction === "up" ? "#c86b18" : event?.direction === "down" ? "#268b55" : "#9a9aa1";
  return {
    id: relation.id || `${relation.source}-${relation.target}`,
    source: relation.source,
    target: relation.target,
    data: { relation, event },
    markerEnd: { type: MarkerType.ArrowClosed, color: stroke },
    animated: Boolean(event),
    style: { stroke, strokeWidth: event ? 2.2 : 1.5 },
  };
}));

const graphNodes = computed(() => layoutGraph(
  (props.segments || []).map((segment) => ({ id: segment.id, data: { segment }, position: { x: 0, y: 0 } })),
  graphEdges.value
));

const graphSignature = computed(() => graphNodes.value.map((node) => node.id).join("|"));
watch(graphSignature, async (sig) => {
  if (!sig) return;
  await nextTick();
  try { await fitView({ padding: 0.16, duration: 180 }); } catch (_) {}
});

function onNodeClick({ node }) { emit("select-segment", node.id); }
function onEdgeClick({ edge }) { emit("select-edge", edge); }
function stageClass(stage) { return stage === "上游" ? "upstream" : stage === "下游" ? "downstream" : "midstream"; }
function signalLabel(value) { return ({ bullish: "綜合偏多", bearish: "綜合偏空", mixed: "多空分歧", neutral: "方向中性", insufficient: "資料不足" }[value] || "資料不足"); }
function signalClass(value) { return `signal-${value || "insufficient"}`; }
function chokeShort(value) { return value?.score == null ? "" : `瓶頸 ${Math.round(Number(value.score))}`; }
function countLabel(segment) {
  const count = segmentDisplayStockCount(segment);
  if (count > 0) return `${count} 檔`;
  if ((segment?.leaders || []).length) return "海外指標";
  return "0 檔";
}
function structureMeta(segment) {
  const parts = [countLabel(segment)];
  const choke = chokeShort(segment?.chokepoint);
  if (choke) parts.push(choke);
  return parts.join(" · ");
}
function capitalMeta(segment) {
  return `${countLabel(segment)} · 強度 ${fmtPct(segment.capital_flow?.flow_intensity_pct, 2)}`;
}
function tone(value) {
  if (value == null || value === "" || typeof value === "boolean") return "";
  const n = Number(value);
  return !Number.isFinite(n) || n === 0 ? "" : n > 0 ? "positive" : "negative";
}
function fmtPct(value, digits = 1) {
  if (value == null || value === "" || typeof value === "boolean") return "—";
  const n = Number(value);
  return Number.isFinite(n) ? `${n >= 0 ? "+" : ""}${n.toFixed(digits)}%` : "—";
}
function money(value) {
  if (value == null || value === "" || typeof value === "boolean") return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  const sign = n > 0 ? "+" : "";
  return Math.abs(n) >= 100
    ? `${sign}${(n / 100).toFixed(1)} 億`
    : `${sign}${n.toLocaleString("zh-TW", { maximumFractionDigits: 1 })} 百萬`;
}
function nodeFlowStyle(segment) {
  const score = Number(segment.capital_flow?.heat_score || 0);
  const strength = Math.min(1, Math.abs(score) / 80);
  if (score > 0) return { "--node-flow-bg": `rgba(207, 65, 57, ${0.07 + strength * 0.2})`, "--node-flow-border": `rgba(184, 52, 48, ${0.3 + strength * 0.45})` };
  if (score < 0) return { "--node-flow-bg": `rgba(31, 134, 112, ${0.06 + strength * 0.18})`, "--node-flow-border": `rgba(24, 118, 99, ${0.28 + strength * 0.42})` };
  return { "--node-flow-bg": "#f5f5f2", "--node-flow-border": "#cfd1ce" };
}
</script>

<style scoped>
.industry-flow { height: 640px; background: #fbfbfc; }
.segment-node { width: 196px; min-height: 94px; display: grid; gap: 0.24rem; padding: 0.65rem 0.72rem; border: 1.5px solid; border-radius: 8px; background: #fff; box-shadow: 0 2px 9px rgba(0,0,0,0.06); }
.segment-node span { font-size: 0.7rem; font-weight: 800; color: var(--muted); }
.segment-node.upstream span { color: #168a4a; }
.segment-node.midstream span { color: #2875c7; }
.segment-node.downstream span { color: #b96818; }
.segment-node strong { font-size: 0.9rem; line-height: 1.25; }
.segment-node small { color: var(--muted); font-size: 0.72rem; font-variant-numeric: tabular-nums; }
.segment-node em { justify-self: start; padding: 0.12rem 0.4rem; border-radius: 4px; background: var(--warn-weak); color: var(--warn); font-size: 0.68rem; font-style: normal; font-weight: 700; }
.segment-node em.signal-badge.signal-bullish { background: #f8dedb; color: #a82e2a; }
.segment-node em.signal-badge.signal-bearish { background: #dceee9; color: #187663; }
.segment-node em.signal-badge.signal-mixed { background: #faead0; color: #8f570d; }
.segment-node em.signal-badge.signal-neutral,
.segment-node em.signal-badge.signal-insufficient { background: #ececea; color: #5f6368; }
.segment-node.upstream { border-color: #52a875; }
.segment-node.midstream { border-color: #669bd2; }
.segment-node.downstream { border-color: #ce985f; }
.segment-node.capital-node { border-color: var(--node-flow-border); background: var(--node-flow-bg); }
.segment-node.capital-node em { background: rgba(255,255,255,0.72); color: var(--text-2); }
.segment-node.capital-node em.positive { color: #ad322d; }
.segment-node.capital-node em.negative { color: #187862; }
.segment-node.selected { outline: 3px solid var(--accent-weak); border-color: var(--accent); }
</style>
