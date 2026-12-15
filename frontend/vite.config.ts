import { defineConfig } from "vitest/config";
import vue from "@vitejs/plugin-vue";

export default defineConfig({
  plugins: [vue()],
  // E2E 隔离栈与生产 frontend 共用 node_modules，用独立缓存目录避免并发争用。
  cacheDir: process.env.VITE_CACHE_DIR ?? "node_modules/.vite",
  server: {
    host: "0.0.0.0",
    port: 8673,
    // 容器内 E2E（Playwright 容器）分别用 http://frontend:8673（旧）与
    // http://frontend_e2e:8673（隔离栈）访问。
    allowedHosts: ["frontend", "frontend_e2e", "127.0.0.1", "localhost"],
    // 端口 8673：避开常用 5173（与其他项目前端防冲突）
    proxy: {
      "/api": {
        target: process.env.API_TARGET ?? "http://127.0.0.1:8000",
        changeOrigin: true,
      },
    },
  },
  test: {
    environment: "jsdom",
    include: ["tests/**/*.spec.ts"],
    exclude: ["tests/e2e/**"],
  },
});
