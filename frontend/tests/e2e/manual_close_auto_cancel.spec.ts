/** F-10-P1（W-P1-6）：人工平仓到 0 → 同 account+contract+direction 的 ARMED 保护单自动撤销。
 *
 *  **证据口径（必读）**：本 spec 跑在隔离栈 autotrade_test + 真实 api_dashboard + 真实
 *  浏览器，没有 `page.route` 伪造任何业务接口。夹具由
 *  `backend/scripts/seed/seed_e2e_manual_close.py` 播种（独立 owner/账号、1 手仓、
 *  目标/对照 ARMED 止损、一条已成交 leg 的平仓任务），并由该脚本调用**生产**
 *  `ManualCloseRunner.run_once()` 推进完成——唯一被替换的是「柜台实时持仓快照」
 *  （真 CTP 才有的外部边界，返回空列表=柜台已 flat）。
 *
 *  ⇒ 这**不是 T3**，不得冒充真实 CTP 验收（W-P1-7 另排期）；也不覆盖真实报单/成交链路。
 *
 *  覆盖点：
 *  1. 内部任务 API：任务 COMPLETED、remaining=0（证明平仓归零判定生效）；
 *  2. 保护单 API：目标单 CANCELLED、**异合约对照单仍 ARMED**（作用域不外扩）、
 *     目标单 error 为空（只改状态，不写失败信息）；
 *  3. `/protective-orders` 页面（admin owner 只读作用域）：目标行「已撤销」、
 *     对照行「保护中」，且目标行无失败红标。
 *
 *  清理：run_e2e.sh 结束时以 `E2E_DELETE=1` 调用同一脚本删除 task/legs/orders/
 *  positions/protective/审计/账号/owner，spec 不额外写库。
 */
import { expect, test, type Page } from "@playwright/test";

const USERNAME = process.env.E2E_USERNAME;
const PASSWORD = process.env.E2E_PASSWORD;

/** 与 seed_e2e_manual_close.py 保持一致的固定夹具 id（幂等，不依赖运行期随机数）。 */
const OWNER_SUFFIX = "_mc";
const TASK_ID = "e2e-f10p1-mc-task";
const PO_TARGET = "e2e-f10p1-mc-po-target";
const PO_CONTROL = "e2e-f10p1-mc-po-control";
const CONTRACT_TARGET = "rb2701";
const CONTRACT_CONTROL = "hc2701";

interface UserRow {
  id: number;
  username: string;
}

interface ProtectiveRow {
  protective_id: string;
  account_id: number;
  contract: string;
  position_direction: string;
  status: string;
  error: string | null;
}

interface CloseTaskView {
  task_id: string;
  status: string;
  contract: string;
  result: { contract: string; remaining: string; terminal_status: string } | null;
}

async function login(page: Page): Promise<void> {
  test.skip(!USERNAME || !PASSWORD, "E2E_USERNAME/E2E_PASSWORD 未配置");
  await page.goto("/login");
  await page.getByPlaceholder("用户名").fill(USERNAME!);
  await page.getByPlaceholder("密码").fill(PASSWORD!);
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/dashboard/);
}

/** 夹具 owner（独立 e2e_ 用户；spec 以 admin owner 作用域只读查看，不登录该用户）。 */
async function findFixtureOwner(page: Page): Promise<UserRow | undefined> {
  const resp = await page.request.get("/api/users");
  expect(resp.ok(), "GET /api/users").toBeTruthy();
  const body = (await resp.json()) as { users: UserRow[] };
  return body.users.find((row) => row.username === `${USERNAME}${OWNER_SUFFIX}`);
}

async function listProtectives(page: Page, ownerId: number): Promise<ProtectiveRow[]> {
  const resp = await page.request.get(`/api/protective-orders?owner_id=${ownerId}`);
  expect(resp.ok(), `GET /api/protective-orders?owner_id=${ownerId}`).toBeTruthy();
  return ((await resp.json()) as { protective_orders: ProtectiveRow[] }).protective_orders;
}

test.describe("人工平仓归零 → 保护单自动撤销（F-10-P1 真实后端）", () => {
  test("平到 0 后目标止损「已撤销」，异合约对照单仍「保护中」", async ({ page }) => {
    await login(page);

    const owner = await findFixtureOwner(page);
    test.skip(
      !owner,
      "未找到 F-10-P1 夹具 owner（seed_e2e_manual_close.py 未播种）：请用 bash scripts/test/run_e2e.sh 运行",
    );

    // ---- 1) 任务链路：真实 runner 已把任务推到终态，且柜台归零 ----
    const taskResp = await page.request.get(`/api/trading/close-tasks/${TASK_ID}`);
    expect(taskResp.ok(), `GET /api/trading/close-tasks/${TASK_ID}`).toBeTruthy();
    const task = (await taskResp.json()) as CloseTaskView;
    expect(task.status).toBe("COMPLETED");
    expect(task.result).toMatchObject({
      contract: CONTRACT_TARGET,
      terminal_status: "COMPLETED",
      remaining: "0",
    });

    // ---- 2) 保护单 API：目标 CANCELLED、对照仍 ARMED、无失败信息 ----
    const rows = await listProtectives(page, owner!.id);
    const target = rows.find((row) => row.protective_id === PO_TARGET);
    const control = rows.find((row) => row.protective_id === PO_CONTROL);
    expect(target, `目标保护单 ${PO_TARGET} 缺失`).toBeTruthy();
    expect(control, `对照保护单 ${PO_CONTROL} 缺失`).toBeTruthy();
    expect(target!.contract).toBe(CONTRACT_TARGET);
    expect(target!.status).toBe("CANCELLED");
    // INV-P1-3：撤销只改状态，不写 error（页面据此不显示“失败信息”红标）。
    expect(target!.error).toBeNull();
    // 核心对照：异合约不得被同一次平仓撤销（作用域不得扩大）。
    expect(control!.contract).toBe(CONTRACT_CONTROL);
    expect(control!.status).toBe("ARMED");

    // ---- 3) 真实页面：admin owner 只读作用域下渲染状态 ----
    await page.goto("/accounts");
    await expect(page.getByRole("heading", { name: "交易账号", level: 1 })).toBeVisible();
    await page.getByTestId("account-owner-filter").click();
    const option = page
      .getByRole("option", { name: `${USERNAME}${OWNER_SUFFIX}` })
      .or(page.locator(".n-base-select-option").filter({ hasText: `${USERNAME}${OWNER_SUFFIX}` }));
    await option.first().click();
    await expect(page.getByTestId("owner-scope-readonly")).toContainText(`${USERNAME}${OWNER_SUFFIX}`);

    // SPA 内跳转（owner 作用域是内存 store，page.goto 会重置）。
    await page.locator("a.nav-item").filter({ hasText: "交易工作台" }).click();
    await expect(page).toHaveURL(/\/dashboard/);
    // owner 只读作用域必须跨页保留（工作台顶部只读横幅）。
    await expect(page.getByTestId("owner-readonly-banner")).toBeVisible({ timeout: 10_000 });
    await page.getByTestId("desk-tab-protective").click();
    // 首访保护单 Tab 要走 Vite 懒加载 + 拉保护单/账户/品种元数据，给足渲染窗口。
    await expect(page.getByTestId("protective-owner-readonly")).toContainText(
      `${USERNAME}${OWNER_SUFFIX}`,
      { timeout: 20_000 },
    );
    await expect(page.getByTestId("protective-error")).toHaveCount(0);

    const targetRow = page.getByTestId("protective-row").filter({ hasText: CONTRACT_TARGET });
    await expect(targetRow).toHaveCount(1, { timeout: 20_000 });
    await expect(targetRow).toContainText("已撤销");
    await expect(targetRow.getByTestId("protective-alert-reason")).toHaveCount(0);

    const controlRow = page.getByTestId("protective-row").filter({ hasText: CONTRACT_CONTROL });
    await expect(controlRow).toHaveCount(1);
    await expect(controlRow).toContainText("保护中");
  });
});
