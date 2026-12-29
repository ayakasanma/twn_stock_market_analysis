/**
 * Cloudflare Workers Free Cron precision dispatcher for twn_stock_market_analysis.
 *
 * Replaces GitHub Actions' laggy free `schedule:` triggers (which can drift 6-8 hours)
 * with exact-minute UTC crons while staying 100% inside Cloudflare Workers Free
 * (5 crons, 100,000 requests/day, $0/month).
 *
 * Before dispatching any weekday market workflow, this worker verifies the
 * official TWSE holiday schedule (with automatic RWD year-parameterized fallback
 * when TWSE OpenAPI rolls over to the upcoming year in late December) so market
 * holidays burn zero GitHub Actions minutes.
 */

export const TWSE_OPENAPI_HOLIDAY_URL =
  "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule";
export const TWSE_RWD_HOLIDAY_URL =
  "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule";

const CLOSED_MARKERS = ["休市", "無交易", "放假", "補假", "停止交易"];

export const CRON_ROUTES = Object.freeze({
  "55 5 * * 1-5": {
    workflow: "refresh-market-close.yml",
    inputs: {},
    requireTradingDay: true,
  },
  "25 8 * * 1-5": {
    workflow: "refresh-mainforce-latest.yml",
    inputs: {},
    requireTradingDay: true,
  },
  "15 9 * * 1-5": {
    workflow: "deploy-cloudflare-pages.yml",
    inputs: { refresh_mode: "daily" },
    requireTradingDay: true,
  },
  "15 14 * * 1-5": {
    workflow: "refresh-etf-holdings.yml",
    inputs: {},
    requireTradingDay: true,
  },
  "30 1 * * 6": {
    workflow: "deploy-cloudflare-pages.yml",
    inputs: { refresh_mode: "daily" },
    requireTradingDay: false,
  },
});

export function taipeiDateIso(now = new Date()) {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Taipei",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(now);
  const byType = Object.fromEntries(parts.map((p) => [p.type, p.value]));
  return `${byType.year}-${byType.month}-${byType.day}`;
}

export function taipeiWeekday(dateIso) {
  const [y, m, d] = dateIso.split("-").map(Number);
  // 0 = Sun .. 6 = Sat
  return new Date(Date.UTC(y, m - 1, d)).getUTCDay();
}

function formatValidIsoDate(year, month, day) {
  if (!Number.isInteger(year) || !Number.isInteger(month) || !Number.isInteger(day)) return null;
  if (year < 1900 || year > 2999 || month < 1 || month > 12 || day < 1 || day > 31) return null;
  const dt = new Date(Date.UTC(year, month - 1, day));
  if (
    dt.getUTCFullYear() !== year
    || dt.getUTCMonth() !== month - 1
    || dt.getUTCDate() !== day
  ) {
    return null;
  }
  return `${String(year).padStart(4, "0")}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
}

export function parseTwseDateIso(raw) {
  const value = String(raw ?? "").trim();
  if (/^\d{7}$/.test(value)) {
    const year = Number(value.slice(0, 3)) + 1911;
    const month = Number(value.slice(3, 5));
    const day = Number(value.slice(5, 7));
    return formatValidIsoDate(year, month, day);
  }
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) {
    const year = Number(value.slice(0, 4));
    const month = Number(value.slice(5, 7));
    const day = Number(value.slice(8, 10));
    return formatValidIsoDate(year, month, day);
  }
  if (/^\d{8}$/.test(value)) {
    const year = Number(value.slice(0, 4));
    const month = Number(value.slice(4, 6));
    const day = Number(value.slice(6, 8));
    return formatValidIsoDate(year, month, day);
  }
  return null;
}

export function normalizeRwdRows(payload) {
  if (!payload || typeof payload !== "object" || String(payload.stat || "").toLowerCase() !== "ok") {
    throw new Error("TWSE RWD holiday response stat is not ok");
  }
  if (!Array.isArray(payload.data) || payload.data.length === 0) {
    throw new Error("TWSE RWD holiday response has no rows");
  }
  return payload.data
    .filter((row) => Array.isArray(row) && row.length >= 2)
    .map((row) => ({
      Date: String(row[0] ?? ""),
      Name: String(row[1] ?? ""),
      Description: String(row[2] ?? ""),
    }));
}

export async function fetchTwseCalendarRowsForYear(year, fetchImpl = fetch) {
  const yearPrefix = `${String(year).padStart(4, "0")}-`;
  try {
    const resp = await fetchImpl(TWSE_OPENAPI_HOLIDAY_URL, {
      headers: {
        Accept: "application/json",
        "User-Agent": "twn-stock-cloudflare-scheduler/1",
      },
    });
    if (resp.ok) {
      const rows = await resp.json();
      if (
        Array.isArray(rows) &&
        rows.some((row) => {
          const parsed = parseTwseDateIso(row?.Date);
          return parsed && parsed.startsWith(yearPrefix);
        })
      ) {
        return { rows, source: "twse_openapi" };
      }
    }
  } catch {
    // Fall through to TWSE official year-parameterized RWD endpoint.
  }

  const rwdUrl = `${TWSE_RWD_HOLIDAY_URL}?date=${String(year).padStart(4, "0")}0101&response=json`;
  const rwdResp = await fetchImpl(rwdUrl, {
    headers: {
      Accept: "application/json",
      "User-Agent": "twn-stock-cloudflare-scheduler/1",
    },
  });
  if (!rwdResp.ok) {
    throw new Error(`TWSE RWD calendar HTTP ${rwdResp.status}`);
  }
  const normalized = normalizeRwdRows(await rwdResp.json());
  if (
    !normalized.some((row) => {
      const parsed = parseTwseDateIso(row.Date);
      return parsed && parsed.startsWith(yearPrefix);
    })
  ) {
    throw new Error(`TWSE RWD calendar does not cover ${year}`);
  }
  return { rows: normalized, source: "twse_rwd_year" };
}

export async function isTaiwanTradingDay(dateIso, fetchImpl = fetch) {
  const dow = taipeiWeekday(dateIso);
  if (dow === 0 || dow === 6) {
    return { tradingDay: false, reason: "weekend", source: "calendar_weekday" };
  }
  const year = Number(dateIso.slice(0, 4));
  try {
    const { rows, source } = await fetchTwseCalendarRowsForYear(year, fetchImpl);
    const matched = rows.filter((row) => parseTwseDateIso(row?.Date) === dateIso);
    if (matched.length === 0) {
      return { tradingDay: true, reason: "weekday_default", source };
    }
    const text = matched.map((row) => `${row?.Name ?? ""} ${row?.Description ?? ""}`).join(" ");
    const closed = CLOSED_MARKERS.some((marker) => text.includes(marker));
    return {
      tradingDay: !closed,
      reason: closed ? "official_closed" : "official_open",
      source,
    };
  } catch (err) {
    // Fail open on transient TWSE network errors so a real trading day is never skipped.
    return {
      tradingDay: true,
      reason: `calendar_fallback:${err?.message || "unknown"}`,
      source: "fallback",
    };
  }
}

export async function handleScheduled(event, env, { fetchImpl = fetch, now = new Date() } = {}) {
  const cron = String(event?.cron || "").trim();
  const route = Object.hasOwn(CRON_ROUTES, cron) ? CRON_ROUTES[cron] : null;
  if (!route) {
    return { dispatched: false, reason: `unmapped_cron:${cron}` };
  }

  const today = taipeiDateIso(now);
  if (route.requireTradingDay) {
    const session = await isTaiwanTradingDay(today, fetchImpl);
    if (!session.tradingDay) {
      return {
        dispatched: false,
        workflow: route.workflow,
        date: today,
        reason: session.reason,
        calendarSource: session.source,
      };
    }
  }

  const owner = String(env?.GITHUB_OWNER || "").trim();
  const repo = String(env?.GITHUB_REPO || "").trim();
  const ref = String(env?.GITHUB_REF || "").trim() || "main";
  const token = String(env?.GITHUB_TOKEN || "").trim();
  if (!owner || !repo || !token) {
    throw new Error("Missing GITHUB_OWNER, GITHUB_REPO, or GITHUB_TOKEN binding");
  }

  const dispatchUrl = `https://api.github.com/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/actions/workflows/${encodeURIComponent(route.workflow)}/dispatches`;
  const resp = await fetchImpl(dispatchUrl, {
    method: "POST",
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "twn-stock-cloudflare-scheduler/1",
    },
    body: JSON.stringify({ ref, inputs: route.inputs }),
  });

  if (!resp.ok) {
    const body = await resp.text().catch(() => "");
    throw new Error(
      `GitHub workflow_dispatch failed for ${route.workflow}: HTTP ${resp.status} ${body.slice(0, 200)}`
    );
  }
  return {
    dispatched: true,
    workflow: route.workflow,
    ref,
    date: today,
    inputs: route.inputs,
  };
}

export default {
  async fetch() {
    // Deliberately expose no public HTTP trigger endpoint.
    return new Response("Not Found", {
      status: 404,
      headers: { "Cache-Control": "no-store" },
    });
  },

  async scheduled(event, env, ctx) {
    const work = handleScheduled(event, env).then((result) => {
      console.log(JSON.stringify({ event: event.cron, ...result }));
    });
    if (ctx && typeof ctx.waitUntil === "function") {
      ctx.waitUntil(work);
    } else {
      await work;
    }
  },
};
