<template>
  <section class="card not-found">
    <span class="ui-pill accent">404</span>
    <h2>找不到這個頁面</h2>
    <p class="muted path-text">網址「{{ route.fullPath }}」不存在或已移至其他工具入口。</p>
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
.not-found { display: grid; justify-items: start; gap: 0.7rem; max-width: 540px; margin: 2.5rem auto; padding: 1.75rem; }
h2, p { margin: 0; }
.path-text { overflow-wrap: anywhere; line-height: 1.5; }
.actions { display: flex; flex-wrap: wrap; gap: 0.65rem; margin-top: 0.45rem; }
.home-link, .secondary-link {
  display: inline-flex; align-items: center; padding: 0.5rem 1rem; border-radius: 980px;
  text-decoration: none; font-size: 0.9rem; font-weight: 600;
}
.home-link { background: var(--accent); color: #fff; }
.secondary-link { background: var(--panel-2); color: var(--text); }
</style>
