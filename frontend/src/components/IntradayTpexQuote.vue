<template>
  <div class="quote-wrap">
    <div ref="widgetRoot" class="quote-widget" :aria-label="`${stockId} 上櫃延遲行情`"></div>
    <p v-if="scriptError" role="status" class="quote-error">外部行情元件暫時無法載入，請到來源網站查看。</p>
    <p class="quote-note">
      TradingView 提供的上櫃延遲行情，實際延遲與最後成交時間以元件顯示為準；
      僅供人工參考，不寫入本站日 K、估值或策略計算。
      <a :href="symbolUrl" target="_blank" rel="noopener noreferrer">到 TradingView 查看 {{ stockId }}</a>
    </p>
  </div>
</template>

<script setup>
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";

const props = defineProps({ stockId: { type: String, required: true } });
const widgetRoot = ref(null);
const scriptError = ref(false);
const symbolUrl = computed(() => `https://www.tradingview.com/symbols/TPEX-${encodeURIComponent(props.stockId)}/`);
let renderGeneration = 0;

function renderWidget() {
  const root = widgetRoot.value;
  if (!root) return;
  const currentGeneration = ++renderGeneration;
  root.replaceChildren();
  scriptError.value = false;
  if (!/^\d{4}$/.test(props.stockId)) return;

  // Official display-only widget. Never read its iframe contents or feed them into models.
  const frame = document.createElement("div");
  frame.className = "tradingview-widget-container__widget";
  const credit = document.createElement("div");
  credit.className = "tradingview-widget-copyright";
  const link = document.createElement("a");
  link.href = symbolUrl.value;
  link.target = "_blank";
  link.rel = "noopener nofollow noreferrer";
  link.textContent = `${props.stockId} performance`;
  credit.append(link, " by TradingView");

  const script = document.createElement("script");
  script.type = "text/javascript";
  script.src = "https://s3.tradingview.com/external-embedding/embed-widget-symbol-info.js";
  script.async = true;
  script.textContent = JSON.stringify({
    symbol: `TPEX:${props.stockId}`,
    colorTheme: "light",
    isTransparent: false,
    locale: "zh_TW",
    width: "100%",
  });
  script.onerror = () => {
    if (currentGeneration === renderGeneration) scriptError.value = true;
  };
  root.append(frame, credit, script);
}

onMounted(renderWidget);
watch(() => props.stockId, async () => {
  await nextTick();
  renderWidget();
});
onUnmounted(() => {
  renderGeneration += 1;
  widgetRoot.value?.replaceChildren();
});
</script>

<style scoped>
.quote-wrap { min-width: 0; }
.quote-widget { width: 100%; min-height: 235px; overflow: hidden; }
.quote-widget :deep(.tradingview-widget-container__widget) { width: 100%; }
.quote-widget :deep(.tradingview-widget-copyright) {
  margin-top: 0.25rem; color: var(--muted); font-size: 0.72rem; text-align: center;
}
.quote-widget :deep(.tradingview-widget-copyright a) { color: var(--accent); }
.quote-note, .quote-error { color: var(--text-2); font-size: 0.76rem; line-height: 1.5; }
.quote-note a { color: var(--accent); }
.quote-error { color: var(--negative); }
</style>
