/** E2E：W-MA-E 切换成功后的 DRAINING / retained 结果展示（**真实后端**）。
 *
 *  数据由 `backend/scripts/seed/seed_e2e_account_runtime.py` 播种（run_e2e.sh 自动调用）：
 *  登录用户 ACTIVE 账号上有 1 个 RUNNING 实例 + 保护单/挂单/CLOSE 减仓意图，
 *  切换目标 TARGET 为未激活账号。
 *
 *  真实调用 `POST /api/accounts/{id}/activate {stop_instances:true}`：
 *  校验请求载荷、成功 toast 区分“实例转保护执行（DRAINING）”与“旧账号继续
 *  在线保护”，并刷新后按后端运行态展示。用例结束恢复 ACTIVE 基线。
 *  隔离栈无 trade_gateway，仅验证 DB 状态机与页面展示；不伪造柜台数据。
 */
import { expect, test, type Page } from "@playwright/test";

const WMAE_USERNAME = process.env.E2E_WMAE_USERNAME ?? "";
const WMAE_PASSWORD = process.env.E2E_WMAE_PASSWORD ?? "";
const ACTIVE = "E2E-WMAE-ACTIVE";
const TARGET = "E2E-WMAE-TARGET";
const CAPACITY_PREFIX = "E2E-WMAE-CAP-";

/** 以 W-MA-E 独立 owner 登录（真实后端）。 */
async function login(page: Page): Promise<void> {
  test.skip(!WMAE_USERNAME || !WMAE_PASSWORD, "E2E_WMAE_USERNAME/PASSWORD 未配置");
  await page.goto("/login");
  await page.getByPlaceholder("用户名").fill(WMAE_USERNAME);
  await page.getByPlaceholder("密码").fill(WMAE_PASSWORD);
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/dashboard/);
}

interface AccountRow {
  id: number;
  name: string;
  is_active: boolean;
  runtime_state?: string;
}

async function listAccounts(page: Page): Promise<AccountRow[]> {
  const resp = await page.request.get("/api/accounts");
  expect(resp.ok()).toBeTruthy();
  return ((await resp.json()) as { accounts: AccountRow[] }).accounts;
}

async function activate(page: Page, id: number, stopInstances: boolean) {
  return page.request.post(`/api/accounts/${id}/activate`, {
    data: { stop_instances: stopInstances },
  });
}

test.describe("账号切换：DRAINING 与旧账号保留（W-MA-E 真实后端）", () => {
  test("成功后提示实例转保护执行、旧账号继续在线保护并刷新三态", async ({ page }) => {
    await login(page);

    // 释放容量夹具（上一文件异常残留时兜底），保证预检容量充足。
    for (const row of (await listAccounts(page)).filter((item) =>
      item.name.startsWith(CAPACITY_PREFIX),
    )) {
      expect((await page.request.delete(`/api/accounts/${row.id}`)).ok()).toBeTruthy();
    }

    let rows = await listAccounts(page);
    let activeRow = rows.find((row) => row.name === ACTIVE);
    const targetRow = rows.find((row) => row.name === TARGET);
    expect(activeRow, "缺少 ACTIVE 账号（seed_e2e_account_runtime.py）").toBeTruthy();
    expect(targetRow, "缺少 TARGET 账号（seed_e2e_account_runtime.py）").toBeTruthy();
    // 基线恢复：确保当前激活账号是 ACTIVE（幂等；RUNNING 实例存在时需转保护）。
    if (!activeRow!.is_active) {
      const restored = await activate(page, activeRow!.id, true);
      expect(restored.ok(), "恢复 ACTIVE 基线失败").toBeTruthy();
      rows = await listAccounts(page);
      activeRow = rows.find((row) => row.name === ACTIVE);
    }
    expect(activeRow!.is_active).toBe(true);

    const activateRequests: Array<Record<string, unknown> | null> = [];
    page.on("request", (request) => {
      if (request.method() === "POST" && /\/api\/accounts\/\d+\/activate$/.test(request.url())) {
        activateRequests.push(request.postDataJSON() as Record<string, unknown> | null);
      }
    });

    try {
      await page.goto("/accounts");
      await page
        .getByTestId("account-row")
        .filter({ hasText: TARGET })
        .getByTestId("account-activate")
        .click();

      const modal = page.locator(".n-modal").filter({ hasText: "切换交易账号" });
      await expect(modal).toBeVisible();
      await expect(modal.getByTestId("account-switch-active-instances")).toContainText(
        "有 1 个策略实例正在运行",
      );
      await expect(modal.getByTestId("account-switch-active-instances")).toContainText(
        "DRAINING",
      );

      await modal.getByTestId("account-switch-stop-instances").click();

      // 请求载荷：显式转保护（不是旧的“停止实例”语义）。
      await expect
        .poll(() => activateRequests.length, { message: "未发起 activate 请求" })
        .toBe(1);
      expect(activateRequests[0]).toEqual({ stop_instances: true });

      // 成功 toast 必须同时说明 DRAINING 与旧账号继续保护。
      const toast = page.locator(".n-message").filter({ hasText: "策略实例已转入保护执行" });
      await expect(toast).toBeVisible();
      await expect(toast).toContainText("已切换激活交易账号");
      await expect(toast).toContainText("1 个策略实例已转入保护执行（DRAINING）");
      await expect(toast).toContainText("旧账号仍有敞口，将继续在线保护");
      await expect(toast).not.toContainText("已停止 1 个实例");

      // 刷新后按后端运行态展示：目标使用中，旧账号保护中并保留原因。
      const targetCard = page.getByTestId("account-row").filter({ hasText: TARGET });
      const oldCard = page.getByTestId("account-row").filter({ hasText: ACTIVE });
      await expect(targetCard.getByTestId("account-state")).toHaveText("使用中");
      await expect(targetCard.getByTestId("account-state")).toHaveAttribute(
        "data-runtime-state",
        "ACTIVE",
      );
      await expect(oldCard.getByTestId("account-state")).toHaveText("保护中");
      await expect(oldCard.getByTestId("account-retained-reasons")).toContainText("保护单");
      await expect(modal).toBeHidden();
    } finally {
      // 恢复基线：ACTIVE 重新激活（si-run 已 DRAINING，不阻塞）。
      const current = await listAccounts(page);
      const activeAgain = current.find((row) => row.name === ACTIVE);
      if (activeAgain && !activeAgain.is_active) {
        const resp = await activate(page, activeAgain.id, true);
        expect(resp.ok(), "恢复 ACTIVE 基线失败").toBeTruthy();
      }
    }
  });
});
