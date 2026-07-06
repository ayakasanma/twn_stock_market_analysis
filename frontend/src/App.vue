<template>
  <div class="app">
    <header class="header">
      <h1>籌碼策略選股軟體</h1>
      <nav>
        <router-link to="/">首頁</router-link>
        <router-link to="/rising">飆風向上股</router-link>
        <router-link to="/high-risk">高危險出貨股</router-link>
        <router-link to="/triple-confirm">三重驗證策略</router-link>
        <router-link to="/pattern-rankings">技術型態排行</router-link>
        <router-link to="/key-branch">關鍵分點</router-link>
        <router-link to="/watchlist">自選股</router-link>
        <router-link to="/theme-manager">主題標籤維護</router-link>
        <router-link to="/seven-factors">七因子</router-link>
        <router-link to="/valuation">估值表</router-link>
        <router-link to="/etf-flow">ETF 進出</router-link>
        <router-link to="/dashboard">儀表板</router-link>
        <router-link to="/chart">K 線 AI</router-link>
      </nav>
    </header>
    <main class="main">
      <router-view />
    </main>
  </div>
</template>

<script setup>
</script>

<style>
  * { box-sizing: border-box; }
  body { margin: 0; font-family: "Microsoft JhengHei", sans-serif; background: #0f1419; color: #e6edf3; }
  .app { min-height: 100vh; display: flex; flex-direction: column; }
  .header { padding: 1rem 1.5rem; background: #161b22; border-bottom: 1px solid #30363d; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 0.5rem; }
  .header h1 { margin: 0; font-size: 1.25rem; font-weight: 600; }
  .header nav { display: flex; gap: 1rem; }
  .header a { color: #58a6ff; text-decoration: none; }
  .header a.router-link-active { color: #fff; font-weight: 600; }
  .main { flex: 1; padding: 1.5rem; max-width: 1200px; margin: 0 auto; width: 100%; }
  table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
  th, td { padding: 0.5rem 0.75rem; text-align: left; border-bottom: 1px solid #30363d; }
  th { background: #21262d; color: #8b949e; font-weight: 600; }
  tr:hover { background: #161b22; }
  .positive { color: #3fb950; }
  .negative { color: #f85149; }
  .muted { color: #8b949e; }
  .card { background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 1rem; margin-bottom: 1rem; }
  .card h2 { margin: 0 0 0.75rem 0; font-size: 1.1rem; }
  button { background: #238636; color: #fff; border: none; padding: 0.5rem 1rem; border-radius: 6px; cursor: pointer; font-size: 0.9rem; }
  button:hover { background: #2ea043; }
  button:disabled { opacity: 0.6; cursor: not-allowed; }
  .loading { color: #8b949e; }
  .error { color: #f85149; }
</style>
