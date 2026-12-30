<template>
  <div ref="root" class="stock-search">
    <input
      :id="inputId"
      v-model="query"
      type="search"
      autocomplete="off"
      role="combobox"
      aria-autocomplete="list"
      :aria-label="placeholder"
      :aria-expanded="open ? 'true' : 'false'"
      :aria-controls="listId"
      :aria-activedescendant="activeIndex >= 0 ? `${listId}-${activeIndex}` : undefined"
      :placeholder="placeholder"
      @focus="openResults"
      @input="onInput"
      @keydown="onKeydown"
      @blur="onBlur"
    />
    <button v-if="query" type="button" class="clear-search" title="清除" aria-label="清除股票搜尋" @mousedown.prevent @click="clear">×</button>
    <div v-if="open" :id="listId" class="stock-options" role="listbox">
      <button
        v-for="(item, index) in matches"
        :id="`${listId}-${index}`"
        :key="item.stock_id"
        type="button"
        role="option"
        :aria-selected="index === activeIndex ? 'true' : 'false'"
        :class="{ active: index === activeIndex }"
        @mousedown.prevent="choose(item, true)"
      >
        <strong><span class="stock-code">{{ item.stock_id }}</span> {{ item.name }}</strong>
        <span>{{ item.precise_group || item.industry || marketLabel(item.market) }}</span>
      </button>
      <p v-if="loadError" class="search-error">{{ loadError }}</p>
      <p v-else-if="loaded && !matches.length">查無相符股票</p>
      <p v-else-if="!loaded">載入股票索引中…</p>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref, shallowRef, watch } from "vue";
import { cachedFetch, fetchJson } from "../stores/apiCache";
import { resolveStock, searchStocks } from "../utils/stockSearch";

const props = defineProps({
  modelValue: { type: String, default: "" },
  placeholder: { type: String, default: "輸入股票代號或名稱" },
  inputId: { type: String, default: "" },
  clearOnSubmit: { type: Boolean, default: false },
  allowDirectCode: { type: Boolean, default: false },
});
const emit = defineEmits(["update:modelValue", "select", "submit"]);

const root = ref(null);
const query = ref("");
const items = shallowRef([]);
const loaded = ref(false);
const loadError = ref("");
const open = ref(false);
const activeIndex = ref(-1);
let blurTimer = null;
const listId = `stock-search-${Math.random().toString(36).slice(2, 9)}`;
const matches = computed(() => searchStocks(items.value, query.value, 8));

function clearBlurTimer() {
  if (blurTimer != null) {
    window.clearTimeout(blurTimer);
    blurTimer = null;
  }
}

function marketLabel(value) {
  const market = String(value || "");
  if (market === "twse") return "上市";
  if (market === "tpex") return "上櫃";
  return market.toUpperCase();
}

function displayValue(item) {
  return item ? `${item.stock_id} ${item.name}`.trim() : String(props.modelValue || "");
}

function syncFromValue() {
  if (root.value?.contains(document.activeElement)) return;
  query.value = displayValue(items.value.find((item) => String(item.stock_id) === String(props.modelValue)));
}

function choose(item, submit = false) {
  clearBlurTimer();
  query.value = displayValue(item);
  emit("update:modelValue", String(item.stock_id));
  emit("select", item);
  open.value = false;
  activeIndex.value = -1;
  if (submit) {
    emit("submit", item);
    if (props.clearOnSubmit) {
      query.value = "";
      emit("update:modelValue", "");
    }
  }
}

function resolveAndSubmit() {
  const result = resolveStock(items.value, query.value);
  if (result.item) {
    choose(result.item, true);
    return true;
  }
  if (matches.value.length === 1) {
    choose(matches.value[0], true);
    return true;
  }
  const trimmed = query.value.trim();
  if (props.allowDirectCode && /^[0-9]{4,6}[A-Za-z]?$/.test(trimmed)) {
    choose({ stock_id: trimmed.toUpperCase(), name: "" }, true);
    return true;
  }
  if (!items.value.length && (/^\d{4}$/.test(trimmed) || /^[A-Za-z][A-Za-z0-9._-]{0,11}$/.test(trimmed))) {
    const fallback = { stock_id: /^\d{4}$/.test(trimmed) ? trimmed : trimmed.toUpperCase(), name: "" };
    choose(fallback, true);
    return true;
  }
  open.value = true;
  activeIndex.value = matches.value.length ? 0 : -1;
  return false;
}

function onInput() {
  clearBlurTimer();
  open.value = true;
  activeIndex.value = -1;
  // Never leave a previous stock ID selected after the user edits the query.
  emit("update:modelValue", /^\d{4}$/.test(query.value.trim()) ? query.value.trim() : "");
}

function onKeydown(event) {
  if (event.key === "ArrowDown") {
    event.preventDefault();
    open.value = true;
    activeIndex.value = Math.min(activeIndex.value + 1, matches.value.length - 1);
  } else if (event.key === "ArrowUp") {
    event.preventDefault();
    activeIndex.value = Math.max(activeIndex.value - 1, 0);
  } else if (event.key === "Enter") {
    event.preventDefault();
    if (open.value && activeIndex.value >= 0 && matches.value[activeIndex.value]) {
      choose(matches.value[activeIndex.value], true);
    } else {
      resolveAndSubmit();
    }
  } else if (event.key === "Escape") {
    open.value = false;
    activeIndex.value = -1;
  }
}

function onBlur() {
  clearBlurTimer();
  blurTimer = window.setTimeout(() => {
    open.value = false;
    blurTimer = null;
  }, 100);
}

function openResults() {
  clearBlurTimer();
  open.value = true;
}

function clear() {
  clearBlurTimer();
  query.value = "";
  emit("update:modelValue", "");
  open.value = true;
  activeIndex.value = -1;
}

function reset() {
  clearBlurTimer();
  query.value = "";
  emit("update:modelValue", "");
  open.value = false;
  activeIndex.value = -1;
}

watch(() => props.modelValue, syncFromValue);
defineExpose({ submit: resolveAndSubmit, reset });

onMounted(async () => {
  try {
    const payload = await cachedFetch("/api/market/stock-index", () => fetchJson("/api/market/stock-index"));
    items.value = payload.items || [];
    loadError.value = "";
  } catch (err) {
    loadError.value = err?.message ? `股票索引載入失敗：${err.message}` : "股票索引暫時無法載入";
  } finally {
    loaded.value = true;
    syncFromValue();
  }
});

onUnmounted(clearBlurTimer);
</script>

<style scoped>
.stock-search { position: relative; min-width: min(280px, 100%); }
.stock-search input { width: 100%; padding-right: 2.1rem; }
.clear-search {
  position: absolute; top: 50%; right: 0.35rem; z-index: 3; transform: translateY(-50%);
  display: inline-flex; align-items: center; justify-content: center;
  width: 1.55rem; height: 1.55rem; padding: 0; border-radius: 6px; background: transparent;
  color: var(--muted); font-size: 1.05rem; line-height: 1;
}
.clear-search:hover { background: var(--panel); color: var(--text); }
.stock-options {
  position: absolute; z-index: 120; inset: calc(100% + 0.35rem) 0 auto; max-height: 320px;
  overflow: auto; padding: 0.3rem; background: var(--card); border: 1px solid var(--border-strong);
  border-radius: var(--radius-sm); box-shadow: var(--shadow-lg);
}
.stock-options button {
  display: flex; align-items: center; justify-content: space-between; gap: 0.75rem;
  width: 100%; padding: 0.55rem 0.7rem; border-radius: 7px; background: transparent;
  color: var(--text); text-align: left; font-weight: 500;
}
.stock-options button:hover, .stock-options button.active { background: var(--accent-weak); }
.stock-options strong { font-size: 0.88rem; font-weight: 600; }
.stock-code { font-variant-numeric: tabular-nums; margin-right: 0.25rem; }
.stock-options span { color: var(--muted); font-size: 0.76rem; white-space: nowrap; }
.stock-options p { margin: 0; padding: 0.65rem 0.7rem; color: var(--muted); font-size: 0.82rem; }
.stock-options p.search-error { color: var(--negative); }
</style>
