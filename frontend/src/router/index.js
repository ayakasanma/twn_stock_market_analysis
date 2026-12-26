import { createRouter, createWebHistory } from "vue-router";

const routes = [
  { path: "/", name: "Home", component: () => import("../views/Home.vue") },
  { path: "/data-manager", name: "DataManager", component: () => import("../views/DataManager.vue") },
  { path: "/strategies", name: "StrategyLab", component: () => import("../views/StrategyLab.vue") },
  { path: "/rising", name: "Rising", component: () => import("../views/Rising.vue") },
  { path: "/high-risk", name: "HighRisk", component: () => import("../views/HighRisk.vue") },
  { path: "/triple-confirm", name: "TripleConfirm", component: () => import("../views/TripleConfirm.vue") },
  { path: "/pattern-rankings", name: "PatternRankings", component: () => import("../views/PatternRankings.vue") },
  { path: "/key-branch", name: "KeyBranch", component: () => import("../views/KeyBranch.vue") },
  { path: "/watchlist", name: "Watchlist", component: () => import("../views/Watchlist.vue") },
  { path: "/theme-manager", name: "ThemeManager", component: () => import("../views/ThemeManager.vue") },
  { path: "/seven-factors", name: "SevenFactors", component: () => import("../views/SevenFactors.vue") },
  { path: "/valuation", name: "Valuation", component: () => import("../views/Valuation.vue") },
  { path: "/etf-flow", name: "EtfFlow", component: () => import("../views/EtfFlow.vue") },
  { path: "/dashboard", name: "Dashboard", component: () => import("../views/Dashboard.vue") },
  { path: "/intraday", name: "Intraday", component: () => import("../views/Intraday.vue") },
  { path: "/chart", name: "ChartAnalysis", component: () => import("../views/ChartAnalysis.vue") },
  { path: "/industry-map", name: "IndustryMap", component: () => import("../views/IndustryMap.vue") },
  { path: "/:pathMatch(.*)*", name: "NotFound", component: () => import("../views/NotFound.vue") },
];

const router = createRouter({
  history: createWebHistory(),
  routes,
});

export default router;
