export function normalizeStockQuery(value) {
  return String(value || "")
    .normalize("NFKC")
    .trim()
    .toLowerCase()
    .replace(/[\s._·]/g, "")
    .replace(/[-*]/g, "")
    .replace(/[()（）]/g, "");
}

function extractSelectedId(items, rawQuery) {
  const trimmed = String(rawQuery || "").trim();
  const fourDigit = trimmed.match(/^(\d{4})(?:\s|$)/)?.[1];
  if (fourDigit) return fourDigit;
  const leading = trimmed.match(/^([0-9A-Za-z._-]+)\s+\S/)?.[1];
  if (!leading || !Array.isArray(items) || !items.length) return "";
  const normalizedLeading = normalizeStockQuery(leading);
  if (!normalizedLeading) return "";
  return items.some((item) => normalizeStockQuery(item?.stock_id) === normalizedLeading) ? leading : "";
}

function scoreStock(item, rawQuery, selectedId = "") {
  if (!item || typeof item !== "object") return null;
  const effectiveId = selectedId || String(rawQuery || "").match(/^\s*(\d{4})(?:\s|$)/)?.[1];
  const q = normalizeStockQuery(effectiveId || rawQuery);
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
  const list = Array.isArray(items) ? items.filter((item) => item && typeof item === "object") : [];
  const selectedId = extractSelectedId(list, query);
  return list
    .map((item) => ({ item, score: scoreStock(item, query, selectedId) }))
    .filter((row) => row.score != null)
    .sort((a, b) => a.score - b.score || String(a.item.stock_id).localeCompare(String(b.item.stock_id), "en", { numeric: true }))
    .slice(0, limit)
    .map((row) => row.item);
}

export function resolveStock(items, query) {
  const list = Array.isArray(items) ? items.filter((item) => item && typeof item === "object") : [];
  const selectedId = extractSelectedId(list, query);
  const q = normalizeStockQuery(selectedId || query);
  if (!q) return { item: null, ambiguous: false };
  const exact = list.filter(
    (item) => normalizeStockQuery(item.stock_id) === q || normalizeStockQuery(item.name) === q
  );
  if (exact.length === 1) return { item: exact[0], ambiguous: false };
  const matches = searchStocks(list, query, 20);
  if (matches.length === 1) return { item: matches[0], ambiguous: false };
  return { item: null, ambiguous: matches.length > 1, matches };
}
