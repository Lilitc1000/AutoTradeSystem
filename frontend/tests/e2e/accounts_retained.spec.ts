/** E2E：W-MA-E 账号运行态与切换预检（**真实后端**，隔离栈 autotrade_test）。
 *
 *  数据由 `backend/scripts/seed/seed_e2e_account_runtime.py` 播种（run_e2e.sh 自动调用）：
 *  同一 owner 下 ACTIVE/RETAINED/IDLE/TARGET + 4 个带保护单的 CAP 账号，
 *  第二个 e2e_ 用户及其 ACTIVE 账号（owner 只读）。
 *
 *  覆盖：
 *  1. ACTIVE/RETAINED/IDLE 三态 + retained_reasons 中文原因（后端 DB 派生）；
 *  2. admin 查看其他 owner 账号时只读（无“设为使用”/无“添加账号”）；
 *  3. 切换预检容量不足（MD_CAPACITY）阻断且不发起 activate；
 *  4. 旧账号有敞口时提示“继续在线保护”，不阻断切换。
 *
 *  隔离栈不启动 trade_gateway/md_gateway：runtime_state 由后端按本地 DB 证据
 *  派生（account_runtime.py），不伪造柜台快照；柜台持仓不可用时
 *  `positions_available=false`，前端会额外提示。用例 3 结束删除 CAP 账号
 *  （级联保护单）释放会话容量，用例 4 才可验证“敞口不阻断”。
 */
import { expect, test, type Page } from "@playwright/test";

const WMAE_USERNAME = process.env.E2E_WMAE_USERNAME ?? "";
const WMAE_PASSWORD = process.env.E2E_WMAE_PASSWORD ?? "";
const OTHER_USERNAME = `${WMAE_USERNAME}_other`;
const ACTIVE = "E2E-WMAE-ACTIVE";
const RETAINED = "E2E-WMAE-RETAINED";
const IDLE = "E2E-WMAE-IDLE";
const TARGET = "E2E-WMAE-TARGET";
const OTHER_ACCOUNT = "E2E-WMAE-OTHER";
const CAPACITY_PREFIX = "E2E-WMAE-CAP-";

/** 以 W-MA-E 独立 owner（e2e_ 前缀）登录，避免污染 E2E_USERNAME 的账号域断言。 */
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
  owner_id: number | null;
  is_active: boolean;
  runtime_state?: string;
  retained_reasons?: string[];
}

async function listAccounts(page: Page, ownerId?: number | null): Promise<AccountRow[]> {
  const suffix = ownerId != null ? `?owner_id=${ownerId}` : "";
  const resp = await page.request.get(`/api/accounts${suffix}`);
  expect(resp.ok(), `GET /api/accounts${suffix}`).toBeTruthy();
  return ((await resp.json()) as { accounts: AccountRow[] }).accounts;
}

/** 删除容量夹具账号（级联保护单），释放 retained 会话容量。幂等。 */
async function releaseCapacityFixtures(page: Page): Promise<number> {
  const rows = (await listAccounts(page)).filter((row) =>
    row.name.startsWith(CAPACITY_PREFIX),
  );
  for (const row of rows) {
    const resp = await page.request.delete(`/api/accounts/${row.id}`);
    expect(resp.ok(), `DELETE 容量夹具 ${row.name}`).toBeTruthy();
  }
  return rows.length;
}

test.describe("账号页：运行态与切换预检（W-MA-E 真实后端）", () => {
  test.beforeEach(async ({ page }) => {
    await login(page);
  });

  test("ACTIVE / RETAINED / IDLE 三态并展示 retained_reasons 中文原因", async ({ page }) => {
    await page.goto("/accounts");
    await expect(page.getByRole("heading", { name: "交易账号", level: 1 })).toBeVisible();

    const activeCard = page.getByTestId("account-row").filter({ hasText: ACTIVE });
    const retainedCard = page.getByTestId("account-row").filter({ hasText: RETAINED });
    const idleCard = page.getByTestId("account-row").filter({ hasText: IDLE });

    await expect(activeCard.getByTestId("account-state")).toHaveText("使用中");
    await expect(activeCard.getByTestId("account-state")).toHaveAttribute(
      "data-runtime-state",
      "ACTIVE",
    );
    await expect(retainedCard.getByTestId("account-state")).toHaveText("保护中");
    await expect(retainedCard.getByTestId("account-state")).toHaveAttribute(
      "data-runtime-state",
      "RETAINED",
    );
    await expect(idleCard.getByTestId("account-state")).toHaveText("未激活");
    await expect(idleCard.getByTestId("account-state")).toHaveAttribute(
      "data-runtime-state",
      "IDLE",
    );

    // 四类本地敞口证据（positions/orders/protective/intent）→ 后端 reasons 全量。
    await expect(retainedCard.getByTestId("account-retained-reasons")).toHaveText(
      "保护原因：持仓、保护单、待执行信号、未完成委托",
    );
    await expect(activeCard.getByTestId("account-retained-reasons")).toHaveCount(0);
    await expect(idleCard.getByTestId("account-retained-reasons")).toHaveCount(0);
  });

  test("admin 查看其他 owner：只读，无“设为使用”与“添加账号”", async ({ page }) => {
    await page.goto("/accounts");
    await expect(page.getByRole("heading", { name: "交易账号", level: 1 })).toBeVisible();

    await page.getByTestId("account-owner-filter").click();
    const option = page
      .getByRole("option", { name: OTHER_USERNAME })
      .or(page.locator(".n-base-select-option").filter({ hasText: OTHER_USERNAME }));
    await option.first().click();

    const otherCard = page.getByTestId("account-row").filter({ hasText: OTHER_ACCOUNT });
    await expect(otherCard).toBeVisible();
    await expect(otherCard.getByTestId("account-state")).toHaveText("其他用户使用中");
    await expect(otherCard.getByTestId("account-activate")).toHaveCount(0);
    await expect(page.getByTestId("account-create")).toHaveCount(0);
  });

  test("预检容量不足：中文阻断文案且不发起 activate", async ({ page }) => {
    const activateCalls: string[] = [];
    page.on("request", (request) => {
      if (request.method() === "POST" && /\/api\/accounts\/\d+\/activate$/.test(request.url())) {
        activateCalls.push(request.url());
      }
    });

    const rows = await listAccounts(page);
    const target = rows.find((row) => row.name.startsWith(CAPACITY_PREFIX));
    test.skip(
      !target,
      "容量夹具未播种：定向运行 run_e2e.sh tests/e2e/accounts_retained.spec.ts 覆盖",
    );
    const preflightResp = await page.request.get(
      `/api/accounts/${target!.id}/switch-preflight`,
    );
    expect(preflightResp.ok()).toBeTruthy();
    const preflight = (await preflightResp.json()) as {
      capacity_ok: boolean;
      blocked_reason: string | null;
      projected_md_sessions: number;
    };
    expect(preflight.capacity_ok).toBe(false);
    expect(preflight.blocked_reason).toBe("MD_CAPACITY");

    try {
      await page.goto("/accounts");
      await page
        .getByTestId("account-row")
        .filter({ hasText: target!.name })
        .getByTestId("account-activate")
        .click();

      const modal = page.locator(".n-modal").filter({ hasText: "切换交易账号" });
      await expect(modal).toBeVisible();
      const blocked = modal.getByTestId("account-switch-blocked");
      await expect(blocked).toContainText("行情会话容量不足，已阻断切换");
      await expect(blocked).toContainText(
        `预计需要 ${preflight.projected_md_sessions} 个账号行情会话`,
      );
      await expect(blocked).toContainText("请先处理其他“保护中”账号");
      await expect(modal.getByTestId("account-switch-capacity")).toContainText("容量不足");
      await expect(modal.getByTestId("account-switch-confirm")).toHaveCount(0);
      await expect(modal.getByTestId("account-switch-stop-instances")).toHaveCount(0);
      await expect(modal.getByTestId("account-switch-blocked-close")).toBeVisible();
      expect(activateCalls, "容量阻断时不得发起 activate").toHaveLength(0);

      await modal.getByTestId("account-switch-blocked-close").click();
      await expect(modal).toBeHidden();
    } finally {
      // 释放容量夹具：否则后续“敞口不阻断/DRAINING”用例都会被容量阻断。
      await releaseCapacityFixtures(page);
    }
  });

  test("旧账号有敞口：提示继续在线保护，不阻断切换", async ({ page }) => {
    // 幂等兜底：上一用例异常中断时也保证容量充足。
    await releaseCapacityFixtures(page);

    await page.goto("/accounts");
    const target = (await listAccounts(page)).find((row) => row.name === TARGET);
    expect(target, "缺少 TARGET 账号（seed_e2e_account_runtime.py）").toBeTruthy();
    const preflightResp = await page.request.get(
      `/api/accounts/${target!.id}/switch-preflight`,
    );
    const preflight = (await preflightResp.json()) as {
      capacity_ok: boolean;
      projected_md_sessions: number;
      retained_after_switch: boolean;
      retained_reasons: string[];
      current_positions_count: number;
      current_orders_count: number;
      current_protective_count: number;
      current_pending_count: number;
      positions_available: boolean;
    };
    expect(preflight.capacity_ok, "释放 CAP 后容量应充足").toBe(true);
    expect(preflight.retained_after_switch).toBe(true);
    expect(preflight.retained_reasons).toEqual(
      expect.arrayContaining(["PROTECTIVE", "PENDING", "OPEN_ORDERS"]),
    );
    expect(preflight.current_positions_count).toBe(2);
    expect(preflight.current_orders_count).toBe(1);
    expect(preflight.current_protective_count).toBe(1);
    expect(preflight.current_pending_count).toBe(1);
    // 隔离栈无 trade_gateway → 柜台快照不可用，本地投影兜底（不伪造柜台数据）。
    expect(preflight.positions_available).toBe(false);

    await page
      .getByTestId("account-row")
      .filter({ hasText: TARGET })
      .getByTestId("account-activate")
      .click();

    const modal = page.locator(".n-modal").filter({ hasText: "切换交易账号" });
    await expect(modal).toBeVisible();
    await expect(modal.getByTestId("account-switch-policy")).toContainText(
      "旧账号有敞口时继续在线保护",
    );
    await expect(modal.getByTestId("account-switch-policy")).toContainText(
      "OPEN 待执行信号会被取消",
    );
    await expect(modal.getByTestId("account-switch-policy")).toContainText(
      "CLOSE 减仓信号与保护单保留",
    );
    await expect(modal.getByTestId("account-switch-capacity")).toContainText(
      `切换后预计占用 ${preflight.projected_md_sessions} 个账号行情会话：容量充足`,
    );

    const retained = modal.getByTestId("account-switch-retained");
    await expect(retained).toContainText("仍保持在线保护");
    await expect(retained).toContainText("保护单、待执行信号、未完成委托");
    await expect(retained).toContainText("持仓/挂单不会迁移到新账号");

    await expect(modal.getByTestId("account-switch-old-account-data")).toContainText(
      "旧账号仍有 2 个持仓 / 1 个挂单 / 1 个保护单 / 1 个待执行减仓信号",
    );
    await expect(modal.getByTestId("account-switch-old-account-data")).toContainText(
      "由旧账号继续在线保护",
    );
    await expect(modal.getByTestId("account-switch-data-unavailable")).toContainText(
      "无法确认旧账号持仓/挂单",
    );
    // 旧账号有 RUNNING 实例（真实 seed）→ 确认入口是“让实例转入保护并切换”，
    // 但旧账号敞口本身仍不阻断（取消即可关闭）。
    await expect(modal.getByTestId("account-switch-stop-instances")).toHaveText(
      "让实例转入保护并切换",
    );
    await expect(modal.getByTestId("account-switch-blocked")).toHaveCount(0);

    await modal.getByTestId("account-switch-cancel").click();
    await expect(modal).toBeHidden();
  });
});
