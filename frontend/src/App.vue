<template>
  <div class="app" :class="{ 'nav-open': navOpen }">
    <aside class="sidebar">
      <div class="brand">
        <div class="brand-icon">籌</div>
        <div class="brand-text">
          <strong>籌碼策略選股</strong>
          <span>台股籌碼與策略</span>
        </div>
      </div>
      <nav class="nav">
        <div
          v-for="g in groups"
          :key="g.label"
          :class="['nav-group', { 'nav-group-secondary': g.secondary }]"
        >
          <p class="nav-label">{{ g.label }}</p>
          <router-link
            v-for="item in g.items"
            :key="item.to"
            :to="item.to"
            class="nav-item"
            @click="navOpen = false"
          >
            <component :is="item.icon" class="nav-icon" :size="18" />
            <span class="nav-text">{{ item.name }}</span>
          </router-link>
        </div>
      </nav>
    </aside>

    <div v-if="navOpen" class="backdrop" @click="navOpen = false"></div>

    <div class="body">
      <header class="topbar">
        <button
          type="button"
          class="menu-btn"
          aria-label="開啟選單"
          :aria-expanded="navOpen ? 'true' : 'false'"
          @click="navOpen = !navOpen"
        >
          <span></span><span></span><span></span>
        </button>
        <h1 class="page-title">{{ pageTitle }}</h1>
      </header>
      <main class="main">
        <router-view />
      </main>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, markRaw, onMounted, onUnmounted } from "vue";
import { useRoute } from "vue-router";
import {
  BadgeCheck, Bot, BriefcaseBusiness, ChartNoAxesCombined, CircleDollarSign, Database,
  FlaskConical, Gauge, House, Network, Radio, Rocket, Search, ShieldAlert, Star, Tags, Target,
} from "@lucide/vue";

const navOpen = ref(false);
const route = useRoute();

function onGlobalKeydown(event) {
  if (event.key === "Escape" && navOpen.value) navOpen.value = false;
}
onMounted(() => window.addEventListener("keydown", onGlobalKeydown));
onUnmounted(() => window.removeEventListener("keydown", onGlobalKeydown));

const groups = [
  {
    label: "總覽",
    items: [
      { to: "/", name: "首頁", icon: markRaw(House) },
      { to: "/dashboard", name: "儀表板", icon: markRaw(Gauge) },
      { to: "/intraday", name: "盤中速覽", icon: markRaw(Radio) },
    ],
  },
  {
    label: "選股策略",
    items: [
      { to: "/strategies", name: "策略實驗室", icon: markRaw(FlaskConical) },
      { to: "/rising", name: "飆風向上股", icon: markRaw(Rocket) },
      { to: "/high-risk", name: "高風險出貨", icon: markRaw(ShieldAlert) },
      { to: "/triple-confirm", name: "三重驗證", icon: markRaw(BadgeCheck) },
      { to: "/seven-factors", name: "七因子模型", icon: markRaw(Target) },
      { to: "/pattern-rankings", name: "技術型態排行", icon: markRaw(ChartNoAxesCombined) },
    ],
  },
  {
    label: "籌碼追蹤",
    items: [
      { to: "/key-branch", name: "關鍵分點", icon: markRaw(Search) },
      { to: "/etf-flow", name: "ETF 工作台", icon: markRaw(BriefcaseBusiness) },
    ],
  },
  {
    label: "分析工具",
    items: [
      { to: "/chart", name: "K 線 AI", icon: markRaw(Bot) },
      { to: "/valuation", name: "估值表", icon: markRaw(CircleDollarSign) },
      { to: "/industry-map", name: "產業地圖", icon: markRaw(Network) },
      { to: "/watchlist", name: "自選股", icon: markRaw(Star) },
    ],
  },
  {
    label: "系統資料",
    secondary: true,
    items: [
      { to: "/theme-manager", name: "主題標籤", icon: markRaw(Tags) },
      { to: "/data-manager", name: "資料庫", icon: markRaw(Database) },
    ],
  },
];

const titleMap = {};
for (const g of groups) for (const it of g.items) titleMap[it.to] = it.name;

const pageTitle = computed(() => titleMap[route.path] || "籌碼策略選股");
</script>

<style>
/* ============ Apple 風設計系統 ============ */
:root {
  --bg: #f5f5f7;
  --card: #ffffff;
  --panel: #f2f2f7;
  --panel-2: #e8e8ed;
  --panel-3: #dcdce1;
  --border: rgba(60, 60, 67, 0.12);
  --border-strong: rgba(60, 60, 67, 0.22);
  --text: #1d1d1f;
  --text-2: #48484d;
  --muted: #86868b;
  --accent: #0071e3;
  --accent-hover: #0a7cf0;
  --accent-weak: rgba(0, 113, 227, 0.1);
  --positive: #1d9a44;
  --positive-weak: rgba(52, 199, 89, 0.14);
  --negative: #e0271c;
  --negative-weak: rgba(255, 59, 48, 0.12);
  --warn: #b25e00;
  --warn-weak: rgba(255, 149, 0, 0.14);
  --radius: 16px;
  --radius-sm: 10px;
  --shadow: 0 1px 2px rgba(0, 0, 0, 0.04), 0 8px 24px rgba(0, 0, 0, 0.06);
  --shadow-lg: 0 4px 12px rgba(0, 0, 0, 0.08), 0 16px 48px rgba(0, 0, 0, 0.1);
  --sidebar-w: 236px;
}

* { box-sizing: border-box; }

body {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro TC", "SF Pro Display",
    "PingFang TC", "Noto Sans TC", "Microsoft JhengHei", sans-serif;
  background: var(--bg);
  color: var(--text);
  -webkit-font-smoothing: antialiased;
}

.app { min-height: 100vh; display: flex; }

/* ---------- 側邊欄 ---------- */
.sidebar {
  position: fixed;
  inset: 0 auto 0 0;
  width: var(--sidebar-w);
  padding: 1rem 0.75rem;
  background: rgba(246, 246, 248, 0.85);
  backdrop-filter: saturate(180%) blur(20px);
  -webkit-backdrop-filter: saturate(180%) blur(20px);
  border-right: 1px solid var(--border);
  overflow-y: auto;
  z-index: 100;
  transition: transform 0.28s cubic-bezier(0.32, 0.72, 0, 1);
}

.brand {
  display: flex;
  align-items: center;
  gap: 0.6rem;
  padding: 0.35rem 0.6rem 1rem;
}
.brand-icon {
  width: 38px;
  height: 38px;
  border-radius: 10px;
  display: grid;
  place-items: center;
  font-weight: 700;
  font-size: 1.15rem;
  color: #fff;
  background: #175c73;
  box-shadow: 0 2px 8px rgba(23, 92, 115, 0.24);
}
.brand-text { display: flex; flex-direction: column; line-height: 1.2; }
.brand-text strong { font-size: 0.95rem; letter-spacing: 0.01em; }
.brand-text span { font-size: 0.74rem; color: var(--muted); }

.nav-group { margin-bottom: 0.9rem; }
.nav-group-secondary {
  margin-top: 1.1rem;
  padding-top: 0.85rem;
  border-top: 1px solid var(--border);
}
.nav-group-secondary .nav-item { font-size: 0.86rem; color: var(--muted); }
.nav-group-secondary .nav-item:hover { color: var(--text); }
.nav-group-secondary .nav-item.router-link-exact-active { color: #fff; }
.nav-label {
  margin: 0 0 0.25rem;
  padding: 0 0.6rem;
  font-size: 0.74rem;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--muted);
}
.nav-item {
  display: flex;
  align-items: center;
  gap: 0.6rem;
  padding: 0.5rem 0.6rem;
  margin-bottom: 2px;
  border-radius: var(--radius-sm);
  color: var(--text-2);
  text-decoration: none;
  font-size: 0.92rem;
  transition: background 0.15s;
}
.nav-item:hover { background: rgba(0, 0, 0, 0.05); }
.nav-item.router-link-exact-active {
  background: var(--accent);
  color: #fff;
  font-weight: 600;
  box-shadow: 0 2px 8px rgba(0, 113, 227, 0.3);
  transition: none;
}
.nav-icon { width: 1.4rem; flex: 0 0 1.4rem; }

/* ---------- 主內容 ---------- */
.body { flex: 1; margin-left: var(--sidebar-w); min-width: 0; display: flex; flex-direction: column; }

.topbar {
  position: sticky;
  top: 0;
  z-index: 50;
  display: flex;
  align-items: center;
  gap: 0.75rem;
  padding: 0.8rem 1.5rem;
  background: rgba(245, 245, 247, 0.8);
  backdrop-filter: saturate(180%) blur(20px);
  -webkit-backdrop-filter: saturate(180%) blur(20px);
  border-bottom: 1px solid var(--border);
}
.page-title { margin: 0; font-size: 1.3rem; font-weight: 700; letter-spacing: -0.01em; }

.menu-btn {
  display: none;
  flex-direction: column;
  justify-content: center;
  gap: 4px;
  width: 38px;
  height: 38px;
  padding: 0 9px;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 10px;
  cursor: pointer;
  box-shadow: none;
}
.menu-btn span { display: block; height: 2px; border-radius: 2px; background: var(--text); }
.menu-btn:hover { background: var(--panel); }

.backdrop {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.3);
  backdrop-filter: blur(2px);
  z-index: 90;
}

.main {
  flex: 1;
  padding: 1.5rem;
  max-width: 1280px;
  margin: 0 auto;
  width: 100%;
}

@media (max-width: 920px) {
  .sidebar { transform: translateX(-100%); box-shadow: none; }
  .nav-open .sidebar { transform: translateX(0); box-shadow: var(--shadow-lg); }
  .body { margin-left: 0; }
  .menu-btn { display: flex; }
}

/* ---------- 卡片 ---------- */
.card {
  background: var(--card);
  border: 1px solid rgba(60, 60, 67, 0.06);
  border-radius: var(--radius);
  padding: 1.25rem;
  margin-bottom: 1.1rem;
  box-shadow: var(--shadow);
}
.card h2 { margin: 0 0 0.75rem; font-size: 1.12rem; font-weight: 700; letter-spacing: -0.01em; }

/* ---------- 表格 ---------- */
table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
th, td { padding: 0.55rem 0.75rem; text-align: left; border-bottom: 1px solid var(--border); }
th {
  background: transparent;
  color: var(--muted);
  font-weight: 600;
  font-size: 0.78rem;
  letter-spacing: 0.03em;
}
tr:hover { background: var(--panel); }
thead tr:hover { background: transparent; }

/* ---------- 按鈕 ---------- */
button {
  background: var(--accent);
  color: #fff;
  border: none;
  padding: 0.5rem 1.1rem;
  border-radius: 980px;
  cursor: pointer;
  font-size: 0.9rem;
  font-weight: 500;
  font-family: inherit;
  transition: background 0.15s, transform 0.1s;
}
button:hover { background: var(--accent-hover); }
button:active { transform: scale(0.98); }
button:disabled { opacity: 0.45; cursor: not-allowed; }

button.secondary {
  background: var(--panel-2);
  color: var(--text);
}
button.secondary:hover:not(:disabled) { background: var(--panel-3); }

button.btn-sm {
  padding: 0.36rem 0.82rem;
  font-size: 0.82rem;
}
button.btn-ghost {
  background: transparent;
  color: var(--text-2);
  border: 1px solid var(--border-strong);
}
button.btn-ghost:hover:not(:disabled) {
  background: var(--panel);
  color: var(--text);
}

/* ---------- 表單元件 ---------- */
input, select, textarea {
  background: var(--card);
  border: 1px solid var(--border-strong);
  color: var(--text);
  border-radius: var(--radius-sm);
  padding: 0.45rem 0.65rem;
  font-size: 0.9rem;
  font-family: inherit;
  transition: border-color 0.15s, box-shadow 0.15s;
}
input:focus, select:focus, textarea:focus {
  outline: none;
  border-color: var(--accent);
  box-shadow: 0 0 0 3.5px var(--accent-weak);
}
button:focus-visible, a:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

/* ---------- 通用語意 ---------- */
.positive { color: var(--positive); }
.negative { color: var(--negative); }
.muted { color: var(--muted); }
.loading { color: var(--muted); }
.error { color: var(--negative); }
.warn { color: var(--warn); }
.stock-link { color: var(--accent); text-decoration: none; font-weight: 600; }
.stock-link:hover { text-decoration: underline; }
.score { color: var(--warn); font-weight: 700; }
.reason { color: var(--muted); font-size: 0.82rem; white-space: normal; line-height: 1.45; }
.num { font-variant-numeric: tabular-nums; }
.table-wrap { overflow-x: auto; max-width: 100%; -webkit-overflow-scrolling: touch; }

/* ---------- 共用精簡元件（全站選用） ---------- */
.page-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.7rem 1rem;
  flex-wrap: wrap;
  margin-bottom: 0.9rem;
}
.page-head-main {
  display: flex;
  flex-direction: column;
  gap: 0.25rem;
  min-width: 0;
}
.page-meta {
  display: flex;
  align-items: center;
  gap: 0.45rem 0.65rem;
  flex-wrap: wrap;
  font-size: 0.82rem;
  color: var(--muted);
}
.page-actions {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  flex-wrap: wrap;
}

.ui-pill {
  display: inline-flex;
  align-items: center;
  gap: 0.25rem;
  padding: 0.18rem 0.58rem;
  border-radius: 999px;
  font-size: 0.76rem;
  font-weight: 600;
  line-height: 1.3;
  white-space: nowrap;
  background: var(--panel);
  color: var(--text-2);
}
.ui-pill.pos { background: var(--positive-weak); color: var(--positive); }
.ui-pill.neg { background: var(--negative-weak); color: var(--negative); }
.ui-pill.warn { background: var(--warn-weak); color: var(--warn); }
.ui-pill.accent { background: var(--accent-weak); color: var(--accent); }
.ui-pill.muted { background: var(--panel); color: var(--muted); font-weight: 500; }

.ui-note {
  margin: 0 0 0.85rem;
  padding: 0.55rem 0.8rem;
  border-radius: var(--radius-sm);
  background: var(--panel);
  color: var(--text-2);
  font-size: 0.82rem;
  line-height: 1.5;
}

.ui-disclosure {
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--card);
  margin-bottom: 0.9rem;
}
.ui-disclosure > summary {
  list-style: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.6rem;
  padding: 0.62rem 0.9rem;
  cursor: pointer;
  font-size: 0.84rem;
  font-weight: 600;
  color: var(--text-2);
  user-select: none;
  border-radius: var(--radius-sm);
  transition: background 0.15s, color 0.15s;
}
.ui-disclosure > summary::-webkit-details-marker { display: none; }
.ui-disclosure > summary::after {
  content: "";
  width: 7px;
  height: 7px;
  flex: 0 0 7px;
  border-right: 1.75px solid var(--muted);
  border-bottom: 1.75px solid var(--muted);
  transform: rotate(45deg);
  transition: transform 0.16s ease;
  margin-top: -2px;
  margin-right: 2px;
}
.ui-disclosure[open] > summary {
  border-bottom: 1px solid var(--border);
  border-radius: var(--radius-sm) var(--radius-sm) 0 0;
  color: var(--text);
}
.ui-disclosure[open] > summary::after {
  transform: rotate(-135deg);
  margin-top: 3px;
}
.ui-disclosure > summary:hover {
  background: var(--panel);
  color: var(--text);
}
.ui-disclosure__body {
  padding: 0.85rem 0.95rem;
  font-size: 0.84rem;
  color: var(--text-2);
  line-height: 1.55;
}
.ui-disclosure__body > .card:last-child {
  box-shadow: none;
  border: 0;
  margin-bottom: 0;
  padding: 0.2rem 0 0;
}
.ui-disclosure--plain {
  background: transparent;
  border-color: transparent;
  margin-bottom: 0;
}
.ui-disclosure--plain > summary {
  padding: 0.3rem 0;
  color: var(--muted);
  font-size: 0.78rem;
  font-weight: 500;
  justify-content: flex-start;
  gap: 0.45rem;
}
.ui-disclosure--plain > summary:hover {
  background: transparent;
  color: var(--text-2);
}
.ui-disclosure--plain[open] > summary {
  border-bottom: 0;
}
.ui-disclosure--plain .ui-disclosure__body {
  padding: 0.35rem 0 0.15rem;
  font-size: 0.78rem;
  color: var(--muted);
}

div.stock-cell {
  display: flex;
  flex-direction: column;
  gap: 0.18rem;
  min-width: 132px;
}
.stock-cell-head {
  display: flex;
  align-items: baseline;
  gap: 0.4rem;
  white-space: nowrap;
}
.stock-cell-code {
  font-size: 0.8rem;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.stock-cell-sub {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.25rem;
  font-size: 0.75rem;
  color: var(--muted);
  line-height: 1.3;
}
.inline-tag {
  display: inline-block;
  padding: 0.08rem 0.38rem;
  border-radius: 6px;
  background: var(--panel);
  color: var(--text-2);
  font-size: 0.74rem;
  line-height: 1.35;
}
</style>
