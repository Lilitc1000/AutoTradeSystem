import { defineConfig } from "@playwright/test";

/** E2E（P1 补）：跑在已有 dev 环境上（vite 8673 + api_dashboard + db/redis），
 *  不起 webServer。凭据经 E2E_USERNAME / E2E_PASSWORD 注入（缺则登录用例跳过）。 */
export default defineConfig({
  testDir: "./tests/e2e",
  timeout: 30_000,
  retries: 0,
  // 所有用例共享同一个临时登录账号；密码用例会临时改密，串行避免互踢。
  workers: 1,
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://127.0.0.1:8673",
    headless: true,
    locale: "zh-CN",
  },
});
