<template>
  <div class="home">
    <div class="card">
      <h2>說明</h2>
      <p>本系統依「權證小哥籌碼策略」實作：飆風向上股（多頭篩選）、高危險出貨股（空頭警示）、七因子模型。</p>
      <p>請先由後端載入資料（股票清單、法人進出、K 線、集保），再使用上方選單查看篩選結果。</p>
    </div>
    <div class="card">
      <h2>資料載入</h2>
      <p class="muted">後端 API：/api/data/load-* ；可搭配排程或手動呼叫。</p>
    </div>
  </div>
</template>

<script setup>
</script>
