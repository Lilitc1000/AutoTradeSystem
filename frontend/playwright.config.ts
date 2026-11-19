import { defineConfig } from "@playwright/test";

/** E2E（P1 补）：跑在已有 dev 环境上（vite 8673 + api_dashboard + db/redis），
 *  不起 webServer。凭据经 E2E_USERNAME / E2E_PASSWORD 注入（缺则登录用例跳过）。
 *
 *  防误连生产：默认只允许打隔离栈 `frontend_e2e`（由 scripts/test/run_e2e.sh 启动，
 *  DB=autotrade_test）。直接 `npx playwright test` 时若未设置 E2E_BASE_URL，或指向
 *  生产前端（127.0.0.1/localhost 等），配置加载即报错拒绝运行；确需打其它环境时
 *  显式设置 `E2E_ALLOW_PRODUCTION=1`。 */
const ISOLATED_HOST = "frontend_e2e";
const DEFAULT_PRODUCTION_BASE_URL = "http://127.0.0.1:8673";

function resolveBaseUrl(): string {
  const raw = process.env.E2E_BASE_URL;
  if (process.env.E2E_ALLOW_PRODUCTION === "1") {
    return raw ?? DEFAULT_PRODUCTION_BASE_URL;
  }
  if (!raw) {
    throw new Error(
      "拒绝运行 E2E：未设置 E2E_BASE_URL。请用 `bash scripts/test/run_e2e.sh`（隔离栈 frontend_e2e），" +
        "确需打生产/其它环境时显式设置 E2E_ALLOW_PRODUCTION=1。",
    );
  }
  let host: string;
  try {
    host = new URL(raw).hostname;
  } catch {
    throw new Error(`拒绝运行 E2E：E2E_BASE_URL 不是合法 URL（${raw}）。`);
  }
  if (host !== ISOLATED_HOST) {
    throw new Error(
      `拒绝运行 E2E：E2E_BASE_URL 指向 ${host}，不是隔离栈 ${ISOLATED_HOST}。` +
        "请用 `bash scripts/test/run_e2e.sh`；确需打生产/其它环境时显式设置 E2E_ALLOW_PRODUCTION=1。",
    );
  }
  return raw;
}

export default defineConfig({
  testDir: "./tests/e2e",
  // 容器内以 uid 1000 运行；默认 test-results 可能属 root 不可写，允许重定向到 /tmp。
  outputDir: process.env.PLAYWRIGHT_OUTPUT_DIR ?? "test-results",
  timeout: 30_000,
  retries: 0,
  // 所有用例共享同一个临时登录账号；密码用例会临时改密，串行避免互踢。
  workers: 1,
  use: {
    baseURL: resolveBaseUrl(),
    headless: true,
    locale: "zh-CN",
  },
});
