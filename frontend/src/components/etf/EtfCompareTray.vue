<template>
  <section class="etf-compare" aria-label="ETF 比較清單">
    <header class="etf-compare__header">
      <button
        type="button"
        class="etf-compare__toggle"
        :aria-expanded="!collapsed"
        aria-controls="etf-compare-content"
        @click="collapsed = !collapsed"
      >
        <GitCompareArrows :size="17" aria-hidden="true" />
        <strong>已選比較</strong>
        <span class="num">{{ items.length }}/{{ maxItems }}</span>
        <span v-if="items.length >= maxItems" class="etf-compare__limit">已達上限</span>
        <ChevronDown :size="16" :class="{ 'is-rotated': !collapsed }" aria-hidden="true" />
      </button>
      <div class="etf-compare__header-actions">
        <button
          v-if="collapsed && items.length >= 2"
          type="button"
          class="etf-compare__quick-open"
          @click="$emit('open')"
        >
          開啟比較
          <ArrowRight :size="15" aria-hidden="true" />
        </button>
        <button
          type="button"
          class="etf-compare__clear"
          :disabled="!items.length"
          @click="$emit('clear')"
        >
          清除全部
        </button>
      </div>
    </header>

    <div id="etf-compare-content" v-show="!collapsed" class="etf-compare__content">
      <div class="etf-compare__items" aria-live="polite">
        <article v-for="item in items" :key="item.etfId" class="etf-compare-card">
          <button
            type="button"
            class="etf-compare-card__remove"
            :aria-label="`移除 ${item.etfId}`"
            @click="$emit('remove', item.etfId)"
          >
            <X :size="15" aria-hidden="true" />
          </button>
          <strong class="num">{{ item.etfId }}</strong>
          <span class="etf-compare-card__name">{{ item.name }}</span>
          <dl>
            <div><dt>匹配分</dt><dd class="num">{{ item.score ?? "—" }}</dd></div>
            <div><dt>20 日動能</dt><dd class="num" :class="`is-${metricTone(item.momentum20d)}`">{{ formatSignedPercent(item.momentum20d) }}</dd></div>
            <div><dt>前十集中</dt><dd class="num">{{ formatPercent(item.concentration) }}</dd></div>
          </dl>
        </article>

        <button
          v-if="items.length < maxItems"
          type="button"
          class="etf-compare__add"
          @click="$emit('add')"
        >
          <Plus :size="20" aria-hidden="true" />
          <span>新增標的</span>
        </button>
        <div v-else class="etf-compare__full-slot" role="status">
          <strong class="num">已達上限（{{ items.length }}/{{ maxItems }}）</strong>
          <span>先移除任一檔即可替換</span>
        </div>
      </div>

      <div class="etf-compare__action">
        <button
          type="button"
          class="etf-compare__open"
          :disabled="items.length < 2"
          @click="$emit('open')"
        >
          開啟完整比較
          <ArrowRight :size="17" aria-hidden="true" />
        </button>
        <small>{{ items.length < 2 ? "至少選擇 2 檔 ETF" : "比較績效、盤面與集中度" }}</small>
      </div>
    </div>
  </section>
</template>

<script setup>
import { ref } from "vue";
import { ArrowRight, ChevronDown, GitCompareArrows, Plus, X } from "@lucide/vue";
import { formatPercent, formatSignedPercent, metricTone } from "./etfWorkbenchModel";

defineProps({
  items: { type: Array, default: () => [] },
  maxItems: { type: Number, default: 5 },
  activeTab: { type: String, default: "decision" },
});

defineEmits(["add", "clear", "open", "remove"]);

const collapsed = ref(false);
</script>

<style src="./etf-compare-tray.css" scoped></style>
