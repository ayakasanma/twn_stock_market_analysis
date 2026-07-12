export function normalizeStockQuery(value) {
  return String(value || "")
    .normalize("NFKC")
    .trim()
    .toLowerCase()
    .replace(/[\s._·]/g, "")
    .replace(/[-*]/g, "")
    .replace(/[()（）]/g, "");
}

function scoreStock(item, rawQuery) {
  const selectedId = String(rawQuery || "").match(/^\s*(\d{4})(?:\s|$)/)?.[1];
  const q = normalizeStockQuery(selectedId || rawQuery);
  if (!q) return null;
  const id = normalizeStockQuery(item.stock_id);
  const name = normalizeStockQuery(item.name);
  if (id === q) return 0;
  if (name === q) return 1;
  if (id.startsWith(q)) return 2;
  if (name.startsWith(q)) return 3;
  if (name.includes(q)) return 4;
  const group = normalizeStockQuery(`${item.precise_group || ""}${item.industry || ""}`);
  if (group.includes(q)) return 5;
  return null;
}

export function searchStocks(items, query, limit = 8) {
  return (items || [])
    .map((item) => ({ item, score: scoreStock(item, query) }))
    .filter((row) => row.score != null)
    .sort((a, b) => a.score - b.score || String(a.item.stock_id).localeCompare(String(b.item.stock_id), "en", { numeric: true }))
    .slice(0, limit)
    .map((row) => row.item);
}

export function resolveStock(items, query) {
  const selectedId = String(query || "").match(/^\s*(\d{4})(?:\s|$)/)?.[1];
  const q = normalizeStockQuery(selectedId || query);
  if (!q) return { item: null, ambiguous: false };
  const exact = (items || []).filter(
    (item) => normalizeStockQuery(item.stock_id) === q || normalizeStockQuery(item.name) === q
  );
  if (exact.length === 1) return { item: exact[0], ambiguous: false };
  const matches = searchStocks(items, query, 20);
  if (matches.length === 1) return { item: matches[0], ambiguous: false };
  return { item: null, ambiguous: matches.length > 1, matches };
}
