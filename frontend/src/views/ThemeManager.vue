<template>
  <div class="theme-manager">
    <div class="card">
      <div class="page-head">
        <div class="page-head-main">
          <div class="page-meta">
            <span class="ui-pill accent num">共 {{ total.toLocaleString() }} 檔</span>
            <span v-if="displayedItems.length !== total" class="ui-pill muted num">顯示 {{ displayedItems.length }} 筆</span>
            <span v-if="isStaticApiMode" class="ui-pill muted">唯讀檢視</span>
          </div>
        </div>
        <div class="page-actions">
          <input
            v-model.trim="q"
            type="search"
            class="search-input"
            placeholder="搜尋代號、名稱、族群或標籤"
            @keyup.enter="onEnterSearch"
          />
          <button v-if="!isStaticApiMode" type="button" class="btn-sm" :disabled="loading" @click="load(true)">
            {{ loading ? "搜尋中…" : "搜尋" }}
          </button>
          <button v-if="!isStaticApiMode" type="button" class="secondary btn-sm" :disabled="rebuilding" @click="bootstrapAll">
            {{ rebuilding ? "建立中…" : "更新主檔並建庫" }}
          </button>
          <button v-if="!isStaticApiMode" type="button" class="secondary btn-sm" :disabled="rebuilding" @click="rebuildAll">
            {{ rebuilding ? "重建中…" : "全量重建標籤" }}
          </button>
          <button v-if="isStaticApiMode" type="button" class="btn-ghost btn-sm" :disabled="loading" @click="load(true)">
            {{ loading ? "載入中…" : "重新整理" }}
          </button>
        </div>
      </div>

      <p v-if="msg" class="ui-note positive">{{ msg }}</p>
      <p v-if="error" class="ui-note error">{{ error }}</p>

      <div v-if="displayedItems.length" class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>股票</th>
              <th>原產業</th>
              <th>精細族群</th>
              <th>{{ isStaticApiMode ? "熱門標籤" : "熱門標籤（以逗號分隔）" }}</th>
              <th v-if="!isStaticApiMode" class="action-col">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in displayedItems" :key="r.stock_id">
              <td>
                <div class="stock-cell-head">
                  <span class="stock-cell-code">{{ r.stock_id }}</span>
                  <router-link :to="`/chart?stock_id=${encodeURIComponent(r.stock_id)}&auto=1`" class="stock-link">{{ r.name || "—" }}</router-link>
                </div>
              </td>
              <td class="muted">{{ r.industry || "—" }}</td>
              <td>
                <template v-if="isStaticApiMode">
                  {{ r.precise_group || "—" }}
                </template>
                <input v-else v-model.trim="r._edit_group" class="cell-input" placeholder="輸入精細族群" />
              </td>
              <td>
                <template v-if="isStaticApiMode">
                  <div v-if="r.hot_tags && r.hot_tags.length" class="tag-list">
                    <span v-for="tag in r.hot_tags" :key="tag" class="inline-tag">{{ tag }}</span>
                  </div>
                  <span v-else class="muted">—</span>
                </template>
                <input v-else v-model.trim="r._edit_tags" class="cell-input cell-input-wide" placeholder="例如：AI伺服器, 散熱" />
              </td>
              <td v-if="!isStaticApiMode" class="action-col">
                <button type="button" class="secondary btn-sm" :disabled="r._saving" @click="saveRow(r)">
                  {{ r._saving ? "儲存中…" : "儲存" }}
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else-if="!loading && !error" class="muted empty-copy">查無相符資料。</p>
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

function onEnterSearch() {
  if (isStaticApiMode) return;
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
.search-input { min-width: 240px; font-size: 0.86rem; padding: 0.38rem 0.65rem; }
.tag-list { display: flex; flex-wrap: wrap; gap: 0.3rem; }
.cell-input { min-width: 170px; width: 100%; font-size: 0.84rem; padding: 0.34rem 0.55rem; }
.cell-input-wide { min-width: 240px; }
.action-col { width: 88px; text-align: right; white-space: nowrap; }
.empty-copy { margin: 0.6rem 0 0; }
table { min-width: 680px; }
</style>
