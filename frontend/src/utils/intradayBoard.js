const TAIPEI_DATE = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit",
});
const TAIPEI_TIME = new Intl.DateTimeFormat("zh-TW", {
  timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

const TAIPEI_CLOCK = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Taipei", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

export function stockMarket(items, stockId) {
  const id = String(stockId || "").trim();
  if (!/^\d{4}$/.test(id) || !Array.isArray(items)) return "";
  const market = items.find((item) => String(item?.stock_id) === id)?.market;
  return market === "twse" || market === "tpex" ? market : "";
}

export function taipeiDate(now = new Date()) {
  return TAIPEI_DATE.format(now);
}

export function shiftIsoDate(isoDate, deltaDays) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(String(isoDate || ""))) return "";
  const ms = Date.parse(`${isoDate}T00:00:00.000Z`);
  if (!Number.isFinite(ms)) return "";
  return new Date(ms + deltaDays * 86_400_000).toISOString().slice(0, 10);
}

export function taipeiCalendarAgeDays(isoDate, now = new Date()) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(String(isoDate || ""))) return null;
  const targetMs = Date.parse(`${isoDate}T00:00:00.000Z`);
  const todayMs = Date.parse(`${taipeiDate(now)}T00:00:00.000Z`);
  if (!Number.isFinite(targetMs) || !Number.isFinite(todayMs)) return null;
  return Math.floor((todayMs - targetMs) / 86_400_000);
}

export function snapshotState(asOf, now = new Date()) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(String(asOf || ""))) return "unavailable";
  if (asOf !== taipeiDate(now)) return "historical";
  const parts = TAIPEI_CLOCK.formatToParts(now);
  const hour = Number(parts.find((part) => part.type === "hour")?.value);
  const minute = Number(parts.find((part) => part.type === "minute")?.value);
  const clock = hour * 60 + minute;
  return clock >= 9 * 60 && clock <= 13 * 60 + 30 ? "session" : "today";
}

export function formatTaipeiTime(value) {
  if (value == null || value === "") return "—";
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? "—" : `${TAIPEI_TIME.format(date)} 台北`;
}

export function formatRankNumber(value, digits = 2) {
  if (value == null || value === "" || typeof value === "boolean") return "—";
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  return number.toLocaleString("zh-TW", { maximumFractionDigits: digits });
}
