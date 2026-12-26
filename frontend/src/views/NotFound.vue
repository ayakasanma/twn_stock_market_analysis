<template>
  <section class="card not-found">
    <p class="eyebrow">404 NOT FOUND</p>
    <h2>找不到這個頁面</h2>
    <p class="muted">網址「{{ route.fullPath }}」不存在或已移至其他工具入口。</p>
    <div class="actions">
      <router-link class="home-link" to="/">返回首頁</router-link>
      <router-link class="secondary-link" to="/chart">開啟 K 線 AI</router-link>
    </div>
  </section>
</template>

<script setup>
import { useRoute } from "vue-router";

const route = useRoute();
</script>

<style scoped>
.not-found { display: grid; gap: 0.65rem; max-width: 560px; margin: 2rem auto; padding: 1.5rem; }
.eyebrow { margin: 0; color: var(--accent); font-size: 0.72rem; font-weight: 800; letter-spacing: 0.08em; }
h2, p { margin: 0; }
.actions { display: flex; flex-wrap: wrap; gap: 0.65rem; margin-top: 0.5rem; }
.home-link, .secondary-link {
  display: inline-flex; align-items: center; padding: 0.5rem 1rem; border-radius: 980px;
  text-decoration: none; font-size: 0.9rem; font-weight: 600;
}
.home-link { background: var(--accent); color: #fff; }
.secondary-link { background: var(--panel-2); color: var(--text); }
</style>
