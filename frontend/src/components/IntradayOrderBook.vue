<template>
  <section class="orderbook-panel" aria-label="五檔委託明細">
    <div class="orderbook-header">
      <h4>五檔委託簿</h4>
      <span v-if="hasBook" class="book-totals">
        買 <b>{{ totalBids.toLocaleString("zh-TW") }}</b> / 賣 <b>{{ totalAsks.toLocaleString("zh-TW") }}</b> 張
      </span>
    </div>

    <div v-if="isIndex" class="orderbook-empty">指數商品不提供五檔委託明細。</div>
    <div v-else-if="!hasBook" class="orderbook-empty">
      {{ priceSource === "yahoo_fallback" ? "目前使用 Yahoo 備援報價，未提供五檔明細。" : "目前無五檔委買委賣掛單資料。" }}
    </div>
    <template v-else>
      <div class="pressure-bar-wrap" :aria-label="`五檔買賣盤力道：委買 ${bidRatioPct ?? 50}%`">
        <div class="pressure-labels">
          <span class="tw-up">委買 {{ bidRatioPct != null ? `${bidRatioPct.toFixed(1)}%` : "—" }}</span>
          <span class="tw-down">委賣 {{ askRatioPct != null ? `${askRatioPct.toFixed(1)}%` : "—" }}</span>
        </div>
        <div class="pressure-track">
          <div class="pressure-bid" :style="{ width: `${bidRatioPct ?? 50}%` }"></div>
          <div class="pressure-ask" :style="{ width: `${askRatioPct ?? 50}%` }"></div>
        </div>
      </div>

      <div class="orderbook-grid">
        <div class="book-side">
          <div class="book-col-head">
            <span>買量(張)</span>
            <span>委買價</span>
          </div>
          <div v-for="(lvl, idx) in paddedBids" :key="`b-${idx}`" class="book-row book-row-bid">
            <div class="depth-bar depth-bid" :style="{ width: barWidth(lvl?.lots) }"></div>
            <span class="lots">{{ lvl ? lvl.lots.toLocaleString("zh-TW") : "—" }}</span>
            <span :class="['price', priceTone(lvl?.price)]">{{ lvl ? formatPrice(lvl.price) : "—" }}</span>
          </div>
        </div>

        <div class="book-side">
          <div class="book-col-head">
            <span>委賣價</span>
            <span>賣量(張)</span>
          </div>
          <div v-for="(lvl, idx) in paddedAsks" :key="`a-${idx}`" class="book-row book-row-ask">
            <div class="depth-bar depth-ask" :style="{ width: barWidth(lvl?.lots) }"></div>
            <span :class="['price', priceTone(lvl?.price)]">{{ lvl ? formatPrice(lvl.price) : "—" }}</span>
            <span class="lots">{{ lvl ? lvl.lots.toLocaleString("zh-TW") : "—" }}</span>
          </div>
        </div>
      </div>
    </template>
  </section>
</template>

<script setup>
import { computed } from "vue";
import { formatPrice, twToneClass } from "../utils/intradayBoard";

const props = defineProps({
  bids: { type: Array, default: () => [] },
  asks: { type: Array, default: () => [] },
  prevClose: { type: Number, default: null },
  limitUp: { type: Number, default: null },
  limitDown: { type: Number, default: null },
  bidRatioPct: { type: Number, default: null },
  isIndex: { type: Boolean, default: false },
  priceSource: { type: String, default: "" },
});

const hasBook = computed(() => !props.isIndex && ((props.bids?.length || 0) > 0 || (props.asks?.length || 0) > 0));
const totalBids = computed(() => (props.bids || []).reduce((s, r) => s + (Number(r?.lots) || 0), 0));
const totalAsks = computed(() => (props.asks || []).reduce((s, r) => s + (Number(r?.lots) || 0), 0));
const askRatioPct = computed(() => (props.bidRatioPct != null ? Math.round((100 - props.bidRatioPct) * 10) / 10 : null));

const maxLots = computed(() => {
  const all = [...(props.bids || []), ...(props.asks || [])].map((r) => Number(r?.lots) || 0);
  return Math.max(1, ...all);
});

const paddedBids = computed(() => Array.from({ length: 5 }, (_, i) => props.bids?.[i] || null));
const paddedAsks = computed(() => Array.from({ length: 5 }, (_, i) => props.asks?.[i] || null));

function barWidth(lots) {
  const n = Number(lots);
  if (!Number.isFinite(n) || n <= 0) return "0%";
  return `${Math.max(4, Math.min(100, Math.round((n / maxLots.value) * 100)))}%`;
}

function priceTone(price) {
  const p = Number(price);
  if (!Number.isFinite(p) || p <= 0) return "tw-flat";
  if (props.limitUp != null && p >= props.limitUp - 1e-6) return "tw-limit-up";
  if (props.limitDown != null && p <= props.limitDown + 1e-6) return "tw-limit-down";
  if (props.prevClose == null) return "tw-flat";
  return twToneClass(p - props.prevClose);
}
</script>

<style scoped>
.orderbook-panel {
  min-width: 0;
  padding: 0.9rem;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--card);
  display: flex;
  flex-direction: column;
  gap: 0.7rem;
}
.orderbook-header {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 0.5rem;
}
.orderbook-header h4 {
  margin: 0;
  font-size: 0.88rem;
  font-weight: 700;
}
.book-totals {
  font-size: 0.74rem;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.book-totals b {
  color: var(--text);
}
.orderbook-empty {
  padding: 1.4rem 0.8rem;
  border-radius: 10px;
  background: var(--panel);
  color: var(--muted);
  font-size: 0.8rem;
  text-align: center;
}
.pressure-bar-wrap {
  display: flex;
  flex-direction: column;
  gap: 0.3rem;
}
.pressure-labels {
  display: flex;
  justify-content: space-between;
  font-size: 0.74rem;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.pressure-track {
  height: 7px;
  border-radius: 999px;
  overflow: hidden;
  display: flex;
  background: var(--panel-2);
}
.pressure-bid {
  background: #d92d20;
  transition: width 0.25s ease;
}
.pressure-ask {
  background: #15803d;
  transition: width 0.25s ease;
}
.orderbook-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0.55rem;
}
.book-side {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 0.25rem;
}
.book-col-head {
  display: flex;
  justify-content: space-between;
  padding: 0 0.35rem 0.2rem;
  border-bottom: 1px solid var(--border);
  font-size: 0.7rem;
  font-weight: 600;
  color: var(--muted);
}
.book-row {
  position: relative;
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 0.32rem 0.4rem;
  border-radius: 6px;
  overflow: hidden;
  font-size: 0.8rem;
  font-variant-numeric: tabular-nums;
}
.depth-bar {
  position: absolute;
  top: 0;
  bottom: 0;
  z-index: 0;
  pointer-events: none;
}
.depth-bid {
  right: 0;
  background: rgba(217, 45, 32, 0.11);
}
.depth-ask {
  left: 0;
  background: rgba(21, 128, 61, 0.11);
}
.lots, .price {
  position: relative;
  z-index: 1;
}
.lots {
  color: var(--text-2);
  font-size: 0.77rem;
}
.price {
  font-weight: 700;
}
.tw-up { color: #d92d20; }
.tw-down { color: #15803d; }
.tw-flat { color: var(--text-2); }
.tw-limit-up {
  color: #ffffff;
  background: #d92d20;
  padding: 0.04rem 0.32rem;
  border-radius: 4px;
}
.tw-limit-down {
  color: #ffffff;
  background: #15803d;
  padding: 0.04rem 0.32rem;
  border-radius: 4px;
}
</style>
