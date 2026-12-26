import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";

export default defineConfig({
  plugins: [vue()],
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes("node_modules")) return undefined;
          if (id.includes("/lightweight-charts/")) return "charts-vendor";
          if (id.includes("/@vue-flow/") || id.includes("/@dagrejs/") || id.includes("/d3-") || id.includes("/@vueuse/")) {
            return "flow-vendor";
          }
          if (id.includes("/vue-router/") || id.includes("/@vue/") || id.includes("/vue/")) {
            return "vue-vendor";
          }
          return undefined;
        },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      "/api": { target: "http://localhost:8000", changeOrigin: true },
      "/intraday/quotes": { target: "http://localhost:8000", changeOrigin: true },
      "/intraday/chart": { target: "http://localhost:8000", changeOrigin: true },
      "/intraday/market-board": { target: "http://localhost:8000", changeOrigin: true },
      "/intraday/tpex-board": { target: "http://localhost:8000", changeOrigin: true },
    },
  },
});
