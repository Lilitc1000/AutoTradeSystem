/** 回测新建弹窗策略快速切换 E2E（F-101）。
 *
 *  真实 Chromium + 真实登录会话（E2E 播种账号），只对业务接口做 route mock
 *  （延迟/载荷），不依赖真实策略库/回测数据。
 *
 *  - 新建回测弹窗快速 A→B 切换；A 详情延迟返回不得覆盖 B；
 *  - 提交载荷 strategy_id / strategy_version 均属于 B。
 */
import { expect, test } from "@playwright/test";
import { login } from "./e2e_helpers";

const STRATEGY_A = {
  id: 1,
  strategy_id: "strat-a",
  name: "策略 A",
  type: "python",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-13T00:00:00",
};
const STRATEGY_B = {
  id: 2,
  strategy_id: "strat-b",
  name: "策略 B",
  type: "python",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-13T00:00:00",
};

function strategyDetail(brief: typeof STRATEGY_A, version: number, changelog: string) {
  return {
    ...brief,
    code: "class S: pass",
    params_schema: {},
    current_version: version,
    versions: [
      {
        version,
        params: {},
        code: "class S: pass",
        code_hash: null,
        params_schema: {},
        changelog,
        created_at: "2026-11-13T00:00:00",
      },
    ],
  };
}

const INSTRUMENTS = {
  instruments: [
    {
      symbol: "rb",
      name: "螺纹钢",
      exchange: "SHFE",
      multiplier: "10",
      tick_size: "1",
      last_close: 3500,
      prev_close: 3480,
      change_pct: 0.5,
      liquidity_group: "RETAIL",
      default_selected: true,
    },
  ],
  liquidity_meta: { stale: false, default_symbols: ["rb"] },
};

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

test.describe("F-101 回测新建弹窗：A→B 快速切换", () => {
  test("A 迟到详情不覆盖 B，提交 strategy_id/version 均属 B", async ({ page }) => {
    test.setTimeout(45_000);
    await login(page);

    let jobBody: Record<string, unknown> | null = null;
    await page.route(/\/api\/strategies$/, (route) =>
      route.fulfill({ json: { strategies: [STRATEGY_A, STRATEGY_B] } }),
    );
    // A 的详情故意延迟，模拟迟到响应；B 立即返回最新版本 v7。
    await page.route(/\/api\/strategies\/strat-a$/, async (route) => {
      await sleep(2_000);
      await route.fulfill({ json: strategyDetail(STRATEGY_A, 3, "A 旧版") });
    });
    await page.route(/\/api\/strategies\/strat-b$/, (route) =>
      route.fulfill({ json: strategyDetail(STRATEGY_B, 7, "B 最新版") }),
    );
    await page.route(/\/api\/market\/instruments$/, (route) =>
      route.fulfill({ json: INSTRUMENTS }),
    );
    await page.route(/\/api\/backtest\/jobs$/, async (route) => {
      jobBody = (route.request().postDataJSON() as Record<string, unknown>) ?? null;
      // 保持弹窗打开，只验证提交载荷（后续详情刷新非本项关注）。
      await route.fulfill({ status: 500, json: { detail: "e2e-only" } });
    });

    await page.goto("/backtest");
    await page.getByTestId("backtest-create").click();
    const modal = page.getByTestId("backtest-create-modal");
    await expect(modal).toBeVisible();

    const strategySelect = page.getByTestId("backtest-strategy-select");
    await strategySelect.click();
    await page.locator(".n-base-select-option").filter({ hasText: "策略 A" }).click();

    // A 在途时立即切 B。
    await strategySelect.click();
    await page.locator(".n-base-select-option").filter({ hasText: "策略 B" }).click();
    // 回测固定使用策略最新版本，不再提供版本下拉。
    await expect(page.getByTestId("backtest-version-select")).toHaveCount(0);

    // 等 A 的迟到响应落地（2s 延迟 + 余量），断言仍为 B。
    await page.waitForTimeout(2_600);
    await expect(strategySelect).toContainText("策略 B");
    await expect(page.getByTestId("backtest-version-select")).toHaveCount(0);

    // 等品种默认勾选加载完成（HIGH 流动性 rb）。
    await expect(page.getByTestId("backtest-instrument-select")).toContainText("rb");

    await page.getByTestId("backtest-create-submit").click();
    await expect.poll(() => jobBody, { timeout: 5_000 }).not.toBeNull();
    // 闭包内赋值，TS 控制流看不到；运行期已由 poll 保证非空。
    const submitted = jobBody as unknown as Record<string, unknown>;
    expect(submitted).toMatchObject({
      strategy_id: "strat-b",
      strategy_version: 7,
    });
    expect(submitted.symbols).toContain("rb");
  });
});
