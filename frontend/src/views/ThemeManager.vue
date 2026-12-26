<template>
  <div class="theme-manager">
    <div class="card">
      <h2>精細族群與熱門標籤維護</h2>
      <p class="muted">可搜尋全市場股票，直接編輯精細族群與 hot_tags。</p>
      <p v-if="isStaticApiMode" class="static-notice">
        線上靜態版為唯讀檢視模式，支援在已匯出的預設清單中即時篩選；編輯與全量重建僅於本機後端啟用。
      </p>
      <div class="tools-row">
        <input v-model.trim="q" placeholder="搜尋代號/名稱/族群/標籤" @keyup.enter="onSearch" />
        <button :disabled="loading" @click="onSearch">{{ loading ? "載入中…" : (isStaticApiMode ? "重新載入" : "搜尋") }}</button>
        <button v-if="!isStaticApiMode" :disabled="rebuilding" @click="bootstrapAll">{{ rebuilding ? "建立中…" : "自動抓資料建庫" }}</button>
        <button v-if="!isStaticApiMode" :disabled="rebuilding" @click="rebuildAll">{{ rebuilding ? "重建中…" : "全量重建標籤" }}</button>
      </div>
      <p v-if="msg" class="positive">{{ msg }}</p>
      <p v-if="error" class="error">{{ error }}</p>
      <p class="muted">共 {{ total }} 檔，顯示 {{ displayedItems.length }} 筆。</p>
    </div>

    <div class="card">
      <div v-if="displayedItems.length" class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>代碼</th>
              <th>名稱</th>
              <th>原產業</th>
              <th>精細族群</th>
              <th>熱門標籤（逗號）</th>
              <th v-if="!isStaticApiMode">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in displayedItems" :key="r.stock_id">
              <td>{{ r.stock_id }}</td>
              <td>
                <router-link :to="`/chart?stock_id=${encodeURIComponent(r.stock_id)}&auto=1`" class="stock-link">{{ r.name || "-" }}</router-link>
              </td>
              <td>{{ r.industry || "-" }}</td>
              <td><input v-model.trim="r._edit_group" :readonly="isStaticApiMode" /></td>
              <td><input v-model.trim="r._edit_tags" :readonly="isStaticApiMode" /></td>
              <td v-if="!isStaticApiMode"><button :disabled="r._saving" @click="saveRow(r)">{{ r._saving ? "儲存中…" : "儲存" }}</button></td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="muted">查無資料。</p>
    </div>
  </div>
</template>

<script setup>
import { computed, ref } from "vue";
import { cachedFetch, fetchJson, isStaticApiMode } from "../stores/apiCache";

const STATIC_THEMES_URL = "/api/themes/stocks?q=&limit=300&offset=0";
const q = ref("");
const loading = ref(false);
const rebuilding = ref(false);
const error = ref("");
const msg = ref("");
const total = ref(0);
const items = ref([]);

const displayedItems = computed(() => {
  if (!isStaticApiMode) return items.value;
  const query = q.value.trim().toLowerCase();
  if (!query) return items.value;
  return items.value.filter((row) => {
    const hay = [
      row.stock_id,
      row.name,
      row.industry,
      row.precise_group,
      ...(row.hot_tags || []),
    ].join(" ").toLowerCase();
    return hay.includes(query);
  });
});

function onSearch() {
  if (isStaticApiMode && items.value.length) {
    load(true);
    return;
  }
  load(true);
}

async function load(force = false) {
  loading.value = true;
  error.value = "";
  msg.value = "";
  try {
    const url = isStaticApiMode
      ? STATIC_THEMES_URL
      : `/api/themes/stocks?q=${encodeURIComponent(q.value)}&limit=300&offset=0`;
    const data = isStaticApiMode
      ? await cachedFetch(STATIC_THEMES_URL, () => fetchJson(STATIC_THEMES_URL, { force }), { force })
      : await fetchJson(url, { method: "GET", force });
    total.value = data.count || 0;
    items.value = (data.items || []).map((x) => ({
      ...x,
      _edit_group: x.precise_group || "",
      _edit_tags: (x.hot_tags || []).join(", "),
      _saving: false,
    }));
  } catch (e) {
    error.value = e?.message || "載入失敗";
    items.value = [];
  } finally {
    loading.value = false;
  }
}

async function saveRow(row) {
  row._saving = true;
  error.value = "";
  msg.value = "";
  try {
    const url =
      `/api/themes/stocks/upsert?stock_id=${encodeURIComponent(row.stock_id)}` +
      `&precise_group=${encodeURIComponent(row._edit_group || "")}` +
      `&hot_tags=${encodeURIComponent(row._edit_tags || "")}`;
    const out = await fetchJson(url, { method: "POST" });
    row.precise_group = out.precise_group || row._edit_group;
    row.hot_tags = out.hot_tags || [];
    row._edit_tags = (row.hot_tags || []).join(", ");
    msg.value = `已儲存 ${row.stock_id}。`;
  } catch (e) {
    error.value = e?.message || `儲存 ${row.stock_id} 失敗`;
  } finally {
    row._saving = false;
  }
}

async function rebuildAll() {
  rebuilding.value = true;
  error.value = "";
  msg.value = "";
  try {
    const out = await fetchJson("/api/data/rebuild-stock-themes", { method: "POST" });
    msg.value = `全量重建完成：${out.count || 0} 檔。`;
    await load(true);
  } catch (e) {
    error.value = e?.message || "重建失敗";
  } finally {
    rebuilding.value = false;
  }
}

async function bootstrapAll() {
  rebuilding.value = true;
  error.value = "";
  msg.value = "";
  try {
    const out = await fetchJson("/api/data/bootstrap-stock-themes?refresh_stock_list=true", { method: "POST" });
    msg.value = `建庫完成：股票主檔 ${out.stock_list_loaded || 0} 筆，主題 ${out.themes_rebuilt || 0} 檔。`;
    await load(true);
  } catch (e) {
    error.value = e?.message || "建庫失敗";
  } finally {
    rebuilding.value = false;
  }
}

load(false);
</script>

<style scoped>
.theme-manager { display: flex; flex-direction: column; gap: 1rem; }
.tools-row { display: flex; gap: 0.5rem; flex-wrap: wrap; }
.static-notice {
  margin: 0.25rem 0 0.75rem;
  padding: 0.55rem 0.7rem;
  border-radius: 8px;
  background: var(--warn-weak);
  color: var(--warn);
  font-size: 0.82rem;
}
.table-wrap { overflow-x: auto; }
table { min-width: 780px; }
input {
  min-width: 180px;
}
</style>
