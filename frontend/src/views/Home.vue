<template>
  <div class="home">
    <div class="card">
      <h2>說明</h2>
      <p>本系統依「權證小哥籌碼策略」實作：飆風向上股（多頭篩選）、高危險出貨股（空頭警示）、七因子模型。</p>
      <p v-if="isStaticApiMode">資料由每日排程預先產生，頁面會直接讀取靜態快取。</p>
      <p v-else>請先由後端載入資料（股票清單、法人進出、K 線、集保），再使用上方選單查看篩選結果。</p>
    </div>
    <div class="card">
      <h2>資料載入</h2>
      <p v-if="isStaticApiMode" class="muted">靜態 API：/static-api/*.json；由 GitHub Actions 盤後更新。</p>
      <p v-else class="muted">後端 API：/api/data/load-* ；可搭配排程或手動呼叫。</p>
    </div>
  </div>
</template>

<script setup>
import { isStaticApiMode } from "../stores/apiCache";
</script>
