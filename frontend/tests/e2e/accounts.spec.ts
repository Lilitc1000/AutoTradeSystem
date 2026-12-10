/** E2E：交易账号手动添加 + 顶栏/账号页切换（P1）。
 *
 *  运行前提：dev 环境已起（frontend 8673 + api_dashboard + db/redis），
 *  且 E2E_USERNAME/E2E_PASSWORD 对应 web_users 中已存在的账号。
 *  `bash scripts/test/run_e2e.sh` 会自动播种临时账号并启动 Playwright 容器。
 *
 *  用例结束时通过 API 删除本次创建的账号，并恢复测试前的激活账号。
 */
import { expect, test, type Page } from "@playwright/test";

const USERNAME = process.env.E2E_USERNAME;
const PASSWORD = process.env.E2E_PASSWORD;
const PREFIX = `E2E-${Date.now()}`;

/** CTP 的 user_id 有效上限（UserID/InvestorID 中更短的 12 字节），
 *  假账号必须合法，否则后端 422 直接拒绝创建（F-115）。
 *  按 UTF-8 字节而非字符数计算（backend/.../ctp/field_limits.py）。 */
const CTP_USER_ID_MAX_BYTES = 12;

let _userIdSeq = 0;
function uniqueUserId(): string {
  _userIdSeq += 1;
  const stamp = Date.now().toString(36).slice(-7);
  // 当前拼法恰好 12 字节：e2e(3) + 时间戳(7) + 序号(2)。
  // 未来若加前缀/后缀，下面断言会立即失败，避免超长 422 被误判成产品缺陷。
  const id = `e2e${stamp}${String(_userIdSeq % 100).padStart(2, "0")}`;
  const bytes = Buffer.byteLength(id, "utf8");
  expect(
    bytes,
    `uniqueUserId 生成的 "${id}" 为 ${bytes} 字节，超过 CTP user_id 上限 ${CTP_USER_ID_MAX_BYTES} 字节`,
  ).toBeLessThanOrEqual(CTP_USER_ID_MAX_BYTES);
  return id;
}

type AccountRow = {
  id: number;
  name: string;
  broker_id: string;
  user_id: string;
  app_id: string;
  auth_required?: boolean | null;
  md_front: string;
  trade_front: string;
  environment: "LIVE" | "SIM" | "UNKNOWN";
  effective_environment: "LIVE" | "SIM";
  environment_warning: string | null;
  ctp_session_profile: "STANDARD" | "DAY_ONLY" | "SIMNOW_7X24";
  is_active: boolean;
  has_auth_code: boolean;
};

type EnvironmentChoice = "SIM" | "LIVE";

async function login(page: Page): Promise<void> {
  test.skip(!USERNAME || !PASSWORD, "E2E_USERNAME/E2E_PASSWORD 未配置");
  await page.goto("/login");
  await page.getByPlaceholder("用户名").fill(USERNAME!);
  await page.getByPlaceholder("密码").fill(PASSWORD!);
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/dashboard/);
}

async function listAccounts(page: Page): Promise<AccountRow[]> {
  const resp = await page.request.get("/api/accounts");
  expect(resp.ok()).toBeTruthy();
  return (await resp.json()).accounts as AccountRow[];
}

/** 保存/纠正后列表刷新是异步的：等 /api/accounts 真正出现目标账号再取，
 *  避免 `find(...)!` 在账号尚未落库时变成 undefined 竞态。
 *  坚持查真实接口（page.request 不走 page.route），不用 mock 掩盖落库/纠正失败。 */
async function waitForAccount(page: Page, name: string): Promise<AccountRow> {
  await expect
    .poll(async () => (await listAccounts(page)).some((a) => a.name === name), {
      message: `账号 ${name} 未出现在 /api/accounts`,
      timeout: 10_000,
    })
    .toBe(true);
  const account = (await listAccounts(page)).find((a) => a.name === name);
  if (!account) throw new Error(`账号 ${name} 在列表刷新后消失`);
  return account;
}

function field(page: Page, testId: string) {
  return page.getByTestId(testId).locator("input");
}

/** Naive UI NSelect：弹层 teleport 到 body，选项用可见文本定位。 */
async function selectEnvironment(page: Page, choice: EnvironmentChoice): Promise<void> {
  const label = choice === "SIM" ? "仿真（SimNow/TTS 等）" : "实盘（真实资金）";
  await page.getByTestId("account-environment").click();
  const option = page
    .getByRole("option", { name: label })
    .or(page.locator(".n-base-select-option").filter({ hasText: label }));
  await option.first().click();
}

type CtpSessionChoice = "STANDARD" | "DAY_ONLY" | "SIMNOW_7X24";

const CTP_SESSION_LABELS: Record<CtpSessionChoice, string> = {
  STANDARD: "标准日盘/夜盘",
  DAY_ONLY: "仅日盘（08:55–15:16，无夜盘）",
  SIMNOW_7X24: "SimNow 7×24（16:00–次日 09:00）",
};

async function selectCtpSessionProfile(page: Page, choice: CtpSessionChoice): Promise<void> {
  const label = CTP_SESSION_LABELS[choice];
  await page.getByTestId("account-ctp-session-select").click();
  const option = page
    .getByRole("option", { name: label })
    .or(page.locator(".n-base-select-option").filter({ hasText: label }));
  await option.first().click();
}

async function fillAccountForm(
  page: Page,
  name: string,
  userId: string,
  brokerId = "9999",
): Promise<void> {
  await field(page, "account-name").fill(name);
  await field(page, "account-broker-id").fill(brokerId);
  await field(page, "account-user-id").fill(userId);
  await field(page, "account-password").fill("e2e-pass-123");
  await field(page, "account-auth-code").fill("0000000000000000");
  await field(page, "account-app-id").fill("simnow_client_test");
  await field(page, "account-md-front").fill("tcp://182.254.243.31:30011");
  await field(page, "account-trade-front").fill("tcp://182.254.243.31:30001");
}

async function addAccount(
  page: Page,
  name: string,
  userId: string,
  opts: { brokerId?: string; environment?: EnvironmentChoice } = {},
): Promise<void> {
  await page.getByTestId("account-create").click();
  await fillAccountForm(page, name, userId, opts.brokerId);
  if (opts.environment) await selectEnvironment(page, opts.environment);
  await page.getByTestId("account-save").click();
  await expect(page.getByTestId("account-row").filter({ hasText: name })).toBeVisible();
}

async function switchViaTopBar(page: Page, name: string): Promise<void> {
  await page.getByTestId("account-switcher").click();
  // S-11：切换器只显示 name（不暴露资金账号）。
  const option = page
    .getByRole("option", { name })
    .or(page.locator(".n-base-select-option").filter({ hasText: name }));
  await option.first().click();
}

/** B-016 预检 mock：真实后端数据与 E2E 假账号无关，按场景注入活动实例/持仓挂单。 */
async function mockSwitchPreflight(
  page: Page,
  state: {
    currentAccountId: number | null;
    activeInstances?: { instance_id: string; status: string }[];
    positions?: number;
    orders?: number;
    positionsAvailable?: boolean;
    ordersAvailable?: boolean;
  },
): Promise<void> {
  const positions = state.positions ?? 0;
  const orders = state.orders ?? 0;
  await page.route(/\/api\/accounts\/\d+\/switch-preflight$/, (route) => {
    const path = new URL(route.request().url()).pathname;
    const targetId = Number(path.split("/")[3]);
    return route.fulfill({
      json: {
        current_account_id: state.currentAccountId,
        target_account_id: targetId,
        active_instances: state.activeInstances ?? [],
        current_positions_count: positions,
        current_orders_count: orders,
        positions_available: state.positionsAvailable ?? true,
        orders_available: state.ordersAvailable ?? true,
        // W-MA-A 后前端还会检查保护单/待执行信号与容量字段；漏掉会让
        // “无风险”场景被误判为需确认（弹窗挡住 activate），这里给完整默认值。
        current_protective_count: 0,
        current_pending_count: 0,
        protective_available: true,
        pending_available: true,
        retained_after_switch: positions > 0 || orders > 0,
        retained_reasons: [],
        projected_md_sessions: null,
        capacity_ok: true,
        blocked_reason: null,
      },
    });
  });
}

test.describe("交易账号：添加与切换", () => {
  let originalActiveId: number | null = null;

  test.beforeEach(async ({ page }) => {
    await login(page);
    originalActiveId = (await listAccounts(page)).find((a) => a.is_active)?.id ?? null;
    await page.goto("/accounts");
    await expect(page.getByRole("heading", { name: "交易账号", level: 1 })).toBeVisible();
  });

  test.afterEach(async ({ page }) => {
    if (!USERNAME || !PASSWORD) return;
    try {
      const accounts = await listAccounts(page);
      for (const account of accounts) {
        if (account.name.startsWith(PREFIX)) {
          await page.request.delete(`/api/accounts/${account.id}`);
        }
      }
      if (originalActiveId !== null) {
        // B-016：E2E 可能残留活动实例；恢复原激活账号时显式允许先停实例，
        // 否则默认 activate 会 409 让清理失败。
        await page.request.post(`/api/accounts/${originalActiveId}/activate`, {
          data: { stop_instances: true },
        });
      }
    } catch {
      // 清理失败不影响用例结论（下次运行用新前缀）
    }
  });

  test("添加两个账号，顶栏切换 + 账号页设为使用均正确", async ({ page }) => {
    // 预检若走真实后端，会依赖当前激活账号的持仓/挂单可用性而弹确认框；
    // 本用例只验证切换后的标签同步，风险确认路径由下方专项用例覆盖。
    await mockSwitchPreflight(page, { currentAccountId: originalActiveId });
    const nameA = `${PREFIX}-A`;
    const nameB = `${PREFIX}-B`;
    const userIdA = uniqueUserId();
    const userIdB = uniqueUserId();

    await addAccount(page, nameA, userIdA);
    await addAccount(page, nameB, userIdB);

    const cardA = page.getByTestId("account-row").filter({ hasText: nameA });
    const cardB = page.getByTestId("account-row").filter({ hasText: nameB });
    await expect(cardA).toBeVisible();
    await expect(cardB).toBeVisible();
    // S-11：账号卡片只显示 name/状态/最近测试，不暴露资金账号与前置
    await expect(cardA).not.toContainText(userIdA);
    await expect(cardA).not.toContainText("tcp://");
    await expect(cardB).not.toContainText(userIdB);
    await expect(cardB).not.toContainText("tcp://");

    // 顶栏下拉切换 → 账号页标签应实时跟随（无需刷新）
    await switchViaTopBar(page, nameB);
    await expect(cardB.getByText("使用中")).toBeVisible();
    await expect(cardA.getByText("未激活")).toBeVisible();

    // 账号页按钮切换 → 顶栏与标签同步
    await cardA.getByTestId("account-activate").click();
    await expect(cardA.getByText("使用中")).toBeVisible();
    await expect(cardB.getByText("未激活")).toBeVisible();

    // UI 删除路径（afterEach 只负责兜底清理 A 与恢复原激活账号）
    await cardB.getByTestId("account-delete").click();
    // 删除不可撤销：先弹 popconfirm，必须点“确认删除”才真正发 DELETE。
    await page.getByRole("button", { name: "确认删除" }).click();
    await expect(cardB).toBeHidden();
  });

  test("列表行在 900/760 下不产生横向滚动", async ({ page }) => {
    const name = `${PREFIX}-LAYOUT`;
    await addAccount(page, name, uniqueUserId());
    const row = page.getByTestId("account-row").filter({ hasText: name });
    await expect(row).toBeVisible();

    for (const width of [900, 760]) {
      await page.setViewportSize({ width, height: 900 });
      await expect(row).toBeVisible();
      // 行内容换行/堆叠，不允许页面或列表卡产生横向滚动。
      const overflow = await page.evaluate(() => ({
        doc: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        list:
          document.querySelector(".account-list")!.scrollWidth -
          document.querySelector(".account-list")!.clientWidth,
      }));
      expect(overflow.doc, `${width}px 页面横向溢出`).toBeLessThanOrEqual(1);
      expect(overflow.list, `${width}px 列表横向溢出`).toBeLessThanOrEqual(1);
      const box = await row.boundingBox();
      expect(box).not.toBeNull();
      expect(box!.x + box!.width).toBeLessThanOrEqual(width + 1);
    }
  });

  test("重复账号 → 409 友好提示，取消后错误消失", async ({ page }) => {
    // 不依赖外部环境预先存在激活账号：E2E 用户没有时自建一个作为「重复账号」基准。
    // 重复创建的唯一性按 (broker_id,user_id) 判定，不要求基准账号处于激活态，
    // 因此这里无需真实 activate；afterEach 统一按 PREFIX 清理，含这个 base。
    let baseline = (await listAccounts(page)).find((a) => a.is_active);
    if (!baseline) {
      const baseName = `${PREFIX}-DUP-BASE`;
      await addAccount(page, baseName, uniqueUserId());
      baseline = await waitForAccount(page, baseName);
    }

    await page.getByTestId("account-create").click();
    await field(page, "account-name").fill(`${PREFIX}-DUP`);
    await field(page, "account-broker-id").fill(baseline.broker_id);
    await field(page, "account-user-id").fill(baseline.user_id);
    await field(page, "account-password").fill("e2e-pass-123");
    await field(page, "account-auth-code").fill("0000000000000000");
    await field(page, "account-md-front").fill(baseline.md_front);
    await field(page, "account-trade-front").fill(baseline.trade_front);
    await page.getByTestId("account-save").click();

    const alert = page.getByTestId("accounts-error");
    await expect(alert).toContainText("已存在");
    await expect(alert).not.toContainText("500");

    await page.getByTestId("account-cancel").click();
    await expect(alert).toBeHidden();
  });

  test("AuthCode 新建必填：清空/纯空白被前端拦截，不发起创建请求", async ({ page }) => {
    const name = `${PREFIX}-NOAUTH`;
    const userId = uniqueUserId();

    // 统计整个用例的创建请求数：每轮都断言没有新增（空串与纯空白两种口径）。
    let createRequests = 0;
    page.on("request", (req) => {
      if (req.method() === "POST" && new URL(req.url()).pathname === "/api/accounts") {
        createRequests += 1;
      }
    });

    // "" = 用户显式清空；"   " = 纯空白。前端 required 校验走 trim，两者都应拦截。
    for (const emptyValue of ["", "   "]) {
      await page.getByTestId("account-create").click();
      // 标签显示必填星号；默认值仍是 SimNow 常用认证码（不改变默认值）
      const authItem = page.locator(".n-form-item").filter({ hasText: "AuthCode" });
      await expect(authItem.locator(".n-form-item-label__asterisk")).toBeVisible();
      await expect(field(page, "account-auth-code")).toHaveValue("0000000000000000");

      await fillAccountForm(page, name, userId);
      await field(page, "account-auth-code").fill(emptyValue);

      const before = createRequests;
      await page.getByTestId("account-save").click();

      await expect(page.getByTestId("accounts-error")).toContainText("请填写：认证码");
      expect(createRequests, `AuthCode 为 "${emptyValue}" 时不应发起 POST /api/accounts`).toBe(
        before,
      );
      await expect(page.getByTestId("account-row").filter({ hasText: name })).toHaveCount(0);

      // 关闭弹窗，下一轮从干净状态重新打开
      await page.getByTestId("account-cancel").click();
      await expect(page.getByTestId("accounts-error")).toBeHidden();
    }
  });

  test("编辑账号：AuthCode 留空表示不修改，不提交空串", async ({ page }) => {
    const name = `${PREFIX}-EDIT-AUTH`;
    const userId = uniqueUserId();
    await addAccount(page, name, userId);

    const card = page.getByTestId("account-row").filter({ hasText: name });
    await card.getByTestId("account-edit").click();

    // 编辑时标签不带必填星号，占位符与提示都明确“留空则不修改”
    const authItem = page.locator(".n-form-item").filter({ hasText: "AuthCode" });
    await expect(authItem.locator(".n-form-item-label__asterisk")).toHaveCount(0);
    await expect(field(page, "account-auth-code")).toHaveValue("");
    await expect(field(page, "account-auth-code")).toHaveAttribute("placeholder", "留空则不修改");
    await expect(page.getByTestId("account-auth-code-hint")).toContainText("留空则不修改");

    const updateRequest = page.waitForRequest(
      (req) =>
        req.method() === "PUT" &&
        /\/api\/accounts\/\d+$/.test(new URL(req.url()).pathname),
    );
    await page.getByTestId("account-save").click();
    const request = await updateRequest;
    // 留空 = 省略 auth_code；提交空串会被后端 422
    expect(request.postDataJSON()).not.toHaveProperty("auth_code");
    await expect(card).toBeVisible();

    const unchanged = (await listAccounts(page)).find((a) => a.name === name)!;
    expect(unchanged.has_auth_code).toBe(true);
  });

  test("有活动实例：先提示，显式“停止实例并切换”才提交 stop_instances", async ({ page }) => {
    const nameA = `${PREFIX}-SW-A`;
    const nameB = `${PREFIX}-SW-B`;
    await addAccount(page, nameA, uniqueUserId());
    await addAccount(page, nameB, uniqueUserId());

    const cardA = page.getByTestId("account-row").filter({ hasText: nameA });
    const cardB = page.getByTestId("account-row").filter({ hasText: nameB });
    await expect(cardB.getByText("未激活")).toBeVisible();

    await mockSwitchPreflight(page, {
      currentAccountId: originalActiveId,
      activeInstances: [{ instance_id: "si-e2e-1", status: "RUNNING" }],
    });

    await cardB.getByTestId("account-activate").click();
    const modal = page.locator(".n-modal").filter({ hasText: "切换交易账号" });
    await expect(modal).toBeVisible();
    await expect(modal.getByTestId("account-switch-active-instances")).toContainText(
      "有 1 个策略实例正在运行",
    );
    await expect(modal).toContainText("之后需在新账号手动启动");

    // 取消不改 active
    await modal.getByTestId("account-switch-cancel").click();
    await expect(cardB.getByText("未激活")).toBeVisible();

    await cardB.getByTestId("account-activate").click();
    await expect(modal).toBeVisible();
    const activateRequest = page.waitForRequest(
      (req) =>
        req.method() === "POST" &&
        /\/api\/accounts\/\d+\/activate$/.test(new URL(req.url()).pathname),
    );
    await modal.getByTestId("account-switch-stop-instances").click();
    const request = await activateRequest;
    expect(request.postDataJSON()).toMatchObject({ stop_instances: true });
    await expect(cardB.getByText("使用中")).toBeVisible();
    await expect(cardA.getByText("未激活")).toBeVisible();
  });

  test("旧账号有持仓/挂单：强提示不迁移，可取消", async ({ page }) => {
    const nameA = `${PREFIX}-OLD-A`;
    const nameB = `${PREFIX}-OLD-B`;
    await addAccount(page, nameA, uniqueUserId());
    await addAccount(page, nameB, uniqueUserId());

    const cardB = page.getByTestId("account-row").filter({ hasText: nameB });
    await mockSwitchPreflight(page, {
      currentAccountId: originalActiveId,
      positions: 2,
      orders: 1,
    });

    await cardB.getByTestId("account-activate").click();
    const modal = page.locator(".n-modal").filter({ hasText: "切换交易账号" });
    await expect(modal.getByTestId("account-switch-old-account-data")).toContainText(
      "旧账号仍有 2 个持仓 / 1 个挂单",
    );
    await expect(modal).toContainText("不会迁移到新账号");
    await expect(modal).toContainText("需切回旧账号自行处理");
    await expect(modal.getByTestId("account-switch-confirm")).toHaveText("仍要切换");

    await modal.getByTestId("account-switch-cancel").click();
    await expect(cardB.getByText("未激活")).toBeVisible();
  });

  test("预检不可用：提示自行核对，仍允许切换", async ({ page }) => {
    // admin 可能看到其他 owner 的 active 账号，不能依赖 originalActiveId。
    // 显式创建一个本 owner 的 base 账号并 API 激活：否则目标账号作为
    // owner 首个账号会被后端自动激活，“设为使用”按钮不渲染。
    const baseName = `${PREFIX}-ACTIVE-BASE`;
    await addAccount(page, baseName, uniqueUserId());
    const base = (await listAccounts(page)).find((a) => a.name === baseName);
    expect(base).toBeTruthy();
    const activated = await page.request.post(`/api/accounts/${base!.id}/activate`, {
      data: { stop_instances: false },
    });
    expect(activated.ok()).toBeTruthy();

    const name = `${PREFIX}-UNAVAIL`;
    await addAccount(page, name, uniqueUserId());
    const card = page.getByTestId("account-row").filter({ hasText: name });
    await expect(card.getByText("未激活")).toBeVisible();

    await mockSwitchPreflight(page, {
      currentAccountId: base!.id,
      positionsAvailable: false,
      ordersAvailable: false,
    });

    await card.getByTestId("account-activate").click();
    const modal = page.locator(".n-modal").filter({ hasText: "切换交易账号" });
    await expect(modal.getByTestId("account-switch-data-unavailable")).toContainText(
      "无法确认旧账号持仓/挂单，请自行核对",
    );
    await expect(modal.getByTestId("account-switch-confirm")).toBeVisible();
    await modal.getByTestId("account-switch-cancel").click();
  });
});

test.describe("交易账号：环境（B-014）", () => {
  let originalActiveId: number | null = null;

  test.beforeEach(async ({ page }) => {
    await login(page);
    originalActiveId = (await listAccounts(page)).find((a) => a.is_active)?.id ?? null;
    await page.goto("/accounts");
    await expect(page.getByRole("heading", { name: "交易账号", level: 1 })).toBeVisible();
  });

  test.afterEach(async ({ page }) => {
    if (!USERNAME || !PASSWORD) return;
    try {
      const accounts = await listAccounts(page);
      for (const account of accounts) {
        if (account.name.startsWith(PREFIX)) {
          await page.request.delete(`/api/accounts/${account.id}`);
        }
      }
      if (originalActiveId !== null) {
        // B-016：E2E 可能残留活动实例；恢复原激活账号时显式允许先停实例，
        // 否则默认 activate 会 409 让清理失败。
        await page.request.post(`/api/accounts/${originalActiveId}/activate`, {
          data: { stop_instances: true },
        });
      }
    } catch {
      // 清理失败不影响用例结论（下次运行用新前缀）
    }
  });

  test("创建可选环境；编辑环境只读且保存不提交 environment", async ({ page }) => {
    const name = `${PREFIX}-ENV`;
    const userId = uniqueUserId();

    await page.getByTestId("account-create").click();
    // 新建默认 UNKNOWN，并显式提示按实盘 fail-closed
    await expect(page.getByTestId("account-environment")).toContainText("未设置");
    await expect(page.getByTestId("account-env-form-unknown")).toContainText("fail-closed");

    // 创建时必须仍可选择 SIM/LIVE；这里选仿真验证请求与列表标签。
    await fillAccountForm(page, name, userId);
    await selectEnvironment(page, "SIM");
    await expect(page.getByTestId("account-env-form-unknown")).toHaveCount(0);
    await page.getByTestId("account-save").click();

    const card = page.getByTestId("account-row").filter({ hasText: name });
    await expect(card).toBeVisible();
    await expect(card.getByTestId("account-env-tag")).toContainText("仿真");
    await expect(card.getByTestId("account-env-effective")).toContainText("实际按仿真校验");

    const created = await waitForAccount(page, name);
    expect(created.environment).toBe("SIM");
    expect(created.effective_environment).toBe("SIM");

    // 编辑：环境只读（无选择器），保存请求不得携带 environment。
    await card.getByTestId("account-edit").click();
    await expect(page.getByTestId("account-env-readonly")).toContainText("仿真");
    await expect(page.getByTestId("account-env-readonly-hint")).toContainText("环境创建后不可修改");
    await expect(page.getByTestId("account-environment")).toHaveCount(0);

    const updateRequest = page.waitForRequest(
      (req) =>
        req.method() === "PUT" &&
        new URL(req.url()).pathname === `/api/accounts/${created.id}`,
    );
    await page.getByTestId("account-save").click();
    const request = await updateRequest;
    expect(request.postDataJSON()).not.toHaveProperty("environment");
    await expect(card.getByTestId("account-env-tag")).toContainText("仿真");

    const unchanged = await waitForAccount(page, name);
    expect(unchanged.environment).toBe("SIM");
  });

  test("admin 纠正环境：无绑定实例成功并提交纠正 payload", async ({ page }) => {
    const name = `${PREFIX}-CORRECT`;
    const userId = uniqueUserId();
    await page.getByTestId("account-create").click();
    await fillAccountForm(page, name, userId);
    await page.getByTestId("account-save").click();

    const card = page.getByTestId("account-row").filter({ hasText: name });
    // 保存是异步的：先等卡片可见，再从真实列表接口确认账号已落库。
    await expect(card).toBeVisible();
    await expect(card.getByTestId("account-env-tag")).toContainText("未设置");
    const account = await waitForAccount(page, name);

    await card.getByTestId("account-correct-environment").click();
    const modal = page.locator(".n-modal").filter({ hasText: "纠正账号环境" });
    await expect(modal).toBeVisible();
    await expect(modal).toContainText("有绑定实例会被拒绝");

    await modal.getByTestId("account-correct-env-select").click();
    const option = page
      .getByRole("option", { name: "实盘（真实资金）" })
      .or(page.locator(".n-base-select-option").filter({ hasText: "实盘（真实资金）" }));
    await option.first().click();
    await modal.getByTestId("account-correct-reason").locator("textarea").fill("E2E：创建时未选择环境");
    const patchRequest = page.waitForRequest(
      (req) =>
        req.method() === "PATCH" &&
        new URL(req.url()).pathname === `/api/accounts/${account.id}/environment`,
    );
    await modal.getByTestId("account-correct-submit").click();
    const request = await patchRequest;
    expect(request.postDataJSON()).toMatchObject({
      environment: "LIVE",
      reason: "E2E：创建时未选择环境",
    });

    await expect(modal).toBeHidden();
    await expect(card.getByTestId("account-env-tag")).toContainText("实盘");
    await expect(card.getByTestId("account-env-effective")).toContainText("实际按实盘校验");

    // 纠正保存同样走异步刷新：轮询真实列表，直到 environment 落为 LIVE。
    await expect
      .poll(async () => (await waitForAccount(page, name)).environment, {
        message: `账号 ${name} 环境未纠正为 LIVE`,
        timeout: 10_000,
      })
      .toBe("LIVE");
    const corrected = await waitForAccount(page, name);
    expect(corrected.effective_environment).toBe("LIVE");
  });

  test("admin 纠正环境：有绑定实例时 409 可读错误留在弹窗内", async ({ page }) => {
    const name = `${PREFIX}-LOCKED`;
    const userId = uniqueUserId();
    await page.getByTestId("account-create").click();
    await fillAccountForm(page, name, userId);
    await page.getByTestId("account-save").click();

    const card = page.getByTestId("account-row").filter({ hasText: name });
    // 保存是异步的：先等卡片可见，再从真实列表接口确认账号已落库。
    await expect(card).toBeVisible();
    const account = await waitForAccount(page, name);
    await page.route(/\/api\/accounts\/\d+\/environment$/, (route) =>
      route.fulfill({
        status: 409,
        json: {
          detail: {
            message: "该账号已有 1 个绑定实例，不能纠正环境",
            account_id: account.id,
            instance_count: 1,
          },
        },
      }),
    );

    await card.getByTestId("account-correct-environment").click();
    const modal = page.locator(".n-modal").filter({ hasText: "纠正账号环境" });
    await modal.getByTestId("account-correct-reason").locator("textarea").fill("E2E：误选环境");
    await modal.getByTestId("account-correct-submit").click();

    await expect(modal.getByTestId("account-correct-error")).toContainText(
      "该账号已有 1 个绑定实例，不能纠正环境",
    );
    await expect(modal).toBeVisible();
    // 环境未被修改
    await modal.getByTestId("account-correct-cancel").click();
    await expect(card.getByTestId("account-env-tag")).toContainText("未设置");
  });

  test("owner 无纠正入口：环境编辑只读", async ({ page }) => {
    // 角色来自 /api/auth/me；mock 后 reload 让 auth store 重新 bootstrap。
    await page.route(/\/api\/auth\/me$/, (route) =>
      route.fulfill({ json: { username: "e2e_owner", role: "user" } }),
    );
    await page.reload();
    await expect(page.getByRole("heading", { name: "交易账号", level: 1 })).toBeVisible();

    const card = page.getByTestId("account-row").first();
    await expect(card).toBeVisible();
    await expect(page.getByTestId("account-correct-environment")).toHaveCount(0);

    await card.getByTestId("account-edit").click();
    await expect(page.getByTestId("account-env-readonly")).toBeVisible();
    await expect(page.getByTestId("account-environment")).toHaveCount(0);
  });

  test("声明仿真但 BrokerID 非 9999 → 黄色警告，不阻断保存", async ({ page }) => {
    const name = `${PREFIX}-WARN`;
    const userId = uniqueUserId();

    await page.getByTestId("account-create").click();
    await fillAccountForm(page, name, userId, "8888");
    await selectEnvironment(page, "SIM");
    // 表单内即时警告，但保存按钮仍可用
    await expect(page.getByTestId("account-env-form-warning")).toContainText("9999");
    await page.getByTestId("account-save").click();

    const card = page.getByTestId("account-row").filter({ hasText: name });
    await expect(card).toBeVisible();
    await expect(card.getByTestId("account-env-tag")).toContainText("仿真");
    await expect(card.getByTestId("account-env-warning")).toContainText("9999");

    const created = await waitForAccount(page, name);
    expect(created.environment).toBe("SIM");
    expect(created.effective_environment).toBe("SIM");
    expect(created.environment_warning).toBe("BROKER_NOT_IN_SIM_HINTS");
  });
});

test.describe("交易账号：CTP 服务窗口", () => {
  let originalActiveId: number | null = null;

  test.beforeEach(async ({ page }) => {
    await login(page);
    originalActiveId = (await listAccounts(page)).find((a) => a.is_active)?.id ?? null;
    await page.goto("/accounts");
    await expect(page.getByRole("heading", { name: "交易账号", level: 1 })).toBeVisible();
  });

  test.afterEach(async ({ page }) => {
    if (!USERNAME || !PASSWORD) return;
    try {
      const accounts = await listAccounts(page);
      for (const account of accounts) {
        if (account.name.startsWith(PREFIX)) {
          await page.request.delete(`/api/accounts/${account.id}`);
        }
      }
      if (originalActiveId !== null) {
        await page.request.post(`/api/accounts/${originalActiveId}/activate`, {
          data: { stop_instances: true },
        });
      }
    } catch {
      // 清理失败不影响用例结论（下次运行用新前缀）
    }
  });

  test("默认标准窗口；编辑可改 SimNow 7×24 并回显当前值", async ({ page }) => {
    const name = `${PREFIX}-CTP`;
    const userId = uniqueUserId();

    await page.getByTestId("account-create").click();
    // 新建默认 STANDARD，并用用户语言说明窗口同时影响行情与交易连接
    await expect(page.getByTestId("account-ctp-session-select")).toContainText("标准日盘/夜盘");
    await expect(page.getByTestId("account-ctp-session-hint")).toContainText("不改变交易环境");

    // 下拉提供三档；DAY_ONLY 只需前端可选（后端枚举可能尚未合并，本用例不提交它）
    await page.getByTestId("account-ctp-session-select").click();
    for (const label of Object.values(CTP_SESSION_LABELS)) {
      const option = page
        .getByRole("option", { name: label })
        .or(page.locator(".n-base-select-option").filter({ hasText: label }));
      await expect(option.first()).toBeVisible();
    }
    // 弹层已展开，直接选回 STANDARD 关闭（值不变），避免重复点击切换器的时序差异。
    await page
      .getByRole("option", { name: CTP_SESSION_LABELS.STANDARD })
      .or(page.locator(".n-base-select-option").filter({ hasText: CTP_SESSION_LABELS.STANDARD }))
      .first()
      .click();

    await fillAccountForm(page, name, userId);
    const createRequest = page.waitForRequest(
      (req) => req.method() === "POST" && new URL(req.url()).pathname === "/api/accounts",
    );
    await page.getByTestId("account-save").click();
    const createdRequest = await createRequest;
    expect(createdRequest.postDataJSON()).toMatchObject({ ctp_session_profile: "STANDARD" });

    const card = page.getByTestId("account-row").filter({ hasText: name });
    await expect(card).toBeVisible();
    await expect(card.getByTestId("account-ctp-session")).toContainText("标准日盘/夜盘");
    const created = (await listAccounts(page)).find((a) => a.name === name)!;
    expect(created.ctp_session_profile).toBe("STANDARD");

    // 编辑：改为 7×24 并提交
    await card.getByTestId("account-edit").click();
    await selectCtpSessionProfile(page, "SIMNOW_7X24");
    const updateRequest = page.waitForRequest(
      (req) =>
        req.method() === "PUT" &&
        new URL(req.url()).pathname === `/api/accounts/${created.id}`,
    );
    await page.getByTestId("account-save").click();
    const updatedRequest = await updateRequest;
    expect(updatedRequest.postDataJSON()).toMatchObject({ ctp_session_profile: "SIMNOW_7X24" });
    await expect(card.getByTestId("account-ctp-session")).toContainText("SimNow 7×24");

    const updated = (await listAccounts(page)).find((a) => a.name === name)!;
    expect(updated.ctp_session_profile).toBe("SIMNOW_7X24");

    // 再次编辑显示当前值，而不是默认项
    await card.getByTestId("account-edit").click();
    await expect(page.getByTestId("account-ctp-session-select")).toContainText("SimNow 7×24");
    await page.getByTestId("account-cancel").click();
  });

  test("后端拒绝非法 CTP 服务窗口时显示中文说明，不回显 API 原文", async ({ page }) => {
    const name = `${PREFIX}-CTP-BAD`;
    await addAccount(page, name, uniqueUserId());
    const card = page.getByTestId("account-row").filter({ hasText: name });
    await card.getByTestId("account-edit").click();

    await page.route(/\/api\/accounts\/\d+$/, (route) =>
      route.fulfill({
        status: 422,
        json: {
          detail: [
            {
              loc: ["body", "ctp_session_profile"],
              msg: "Input should be 'STANDARD', 'DAY_ONLY' or 'SIMNOW_7X24'",
              type: "literal_error",
            },
          ],
        },
      }),
    );

    await page.getByTestId("account-save").click();
    const alert = page.getByTestId("accounts-error");
    await expect(alert).toContainText("CTP 服务窗口只能选择");
    await expect(alert).not.toContainText("Input should be");
    await expect(alert).not.toContainText("API /");
    await expect(alert).not.toContainText("422");
  });
});

/** R-25：认证开关真实浏览器回归。
 *
 *  只创建/删除本用例前缀的临时账号，绝不读写真实 1458 等生产账号；
 *  数据落到真实后端（page.request 不走 mock），验证前端表单与后端 422 文案。
 */
const E2E_ACCOUNT_PREFIX = `E2E-R25-${Date.now()}`;

async function fillAccountWithoutAuth(
  page: Page,
  name: string,
  userId: string,
): Promise<void> {
  await field(page, "account-name").fill(name);
  await field(page, "account-broker-id").fill("9999");
  await field(page, "account-user-id").fill(userId);
  await field(page, "account-password").fill("e2e-pass-123");
  await field(page, "account-md-front").fill("tcp://182.254.243.31:30011");
  await field(page, "account-trade-front").fill("tcp://182.254.243.31:30001");
}

test.describe("交易账号：认证开关（R-25）", () => {
  let originalActiveId: number | null = null;

  test.beforeEach(async ({ page }) => {
    await login(page);
    // 新建账号会被后端自动激活（auto_activated）；先记录原激活账号，用例结束恢复，
    // 避免临时账号污染后续 spec 的激活上下文。
    originalActiveId = (await listAccounts(page)).find((a) => a.is_active)?.id ?? null;
    await page.goto("/accounts");
    await expect(page.getByRole("heading", { name: "交易账号", level: 1 })).toBeVisible();
  });

  test.afterEach(async ({ page }) => {
    if (!USERNAME || !PASSWORD) return;
    try {
      const accounts = await listAccounts(page);
      for (const account of accounts) {
        if (account.name.startsWith(E2E_ACCOUNT_PREFIX)) {
          await page.request.delete(`/api/accounts/${account.id}`);
        }
      }
      if (originalActiveId !== null) {
        // B-016：E2E 可能残留活动实例；恢复原激活账号时显式允许先停实例。
        await page.request.post(`/api/accounts/${originalActiveId}/activate`, {
          data: { stop_instances: true },
        });
      }
    } catch {
      // 清理失败不影响用例结论（下次运行用新前缀）
    }
  });

  test("新建默认认证必填；关闭后 AppID/AuthCode 可空并落库为空", async ({ page }) => {
    await page.getByTestId("account-create").click();
    // 新建默认开启（SimNow/看穿式口径）：开关为 true、字段必填且有默认值。
    await expect(page.getByTestId("account-auth-required")).toHaveAttribute("aria-checked", "true");
    await expect(page.getByTestId("account-auth-required-hint")).toContainText("必填");
    await expect(field(page, "account-auth-code")).toHaveValue("0000000000000000");
    await expect(field(page, "account-app-id")).toHaveValue("simnow_client_test");

    // 关闭认证：清空 SimNow 预填值，必填星号消失，允许空 AppID/AuthCode。
    await page.getByTestId("account-auth-required").click();
    await expect(page.getByTestId("account-auth-required")).toHaveAttribute("aria-checked", "false");
    await expect(page.getByTestId("account-auth-required-hint")).toContainText("可为空");
    await expect(field(page, "account-auth-code")).toHaveValue("");
    await expect(field(page, "account-app-id")).toHaveValue("");
    await expect(
      page.locator(".n-form-item").filter({ hasText: "AuthCode" }).locator(".n-form-item-label__asterisk"),
    ).toHaveCount(0);

    const name = `${E2E_ACCOUNT_PREFIX}-NSIGHT`;
    const userId = uniqueUserId();
    await fillAccountWithoutAuth(page, name, userId);
    const createRequest = page.waitForRequest(
      (req) => req.method() === "POST" && new URL(req.url()).pathname === "/api/accounts",
    );
    await page.getByTestId("account-save").click();
    const request = await createRequest;
    expect(request.postDataJSON()).toMatchObject({
      auth_required: false,
      app_id: "",
      auth_code: "",
    });

    const card = page.getByTestId("account-row").filter({ hasText: name });
    await expect(card).toBeVisible();
    await expect(card.getByTestId("account-auth-required-tag")).toHaveText("认证可选");

    const created = await waitForAccount(page, name);
    expect(created.auth_required).toBe(false);
    expect(created.app_id).toBe("");
    expect(created.has_auth_code).toBe(false);
  });

  test("编辑回显关闭状态；打开认证缺值前端中文拦截；真实后端 422 中文提示", async ({ page }) => {
    const name = `${E2E_ACCOUNT_PREFIX}-EDIT`;
    const userId = uniqueUserId();
    await page.getByTestId("account-create").click();
    await page.getByTestId("account-auth-required").click();
    await expect(page.getByTestId("account-auth-required")).toHaveAttribute("aria-checked", "false");
    await fillAccountWithoutAuth(page, name, userId);
    await page.getByTestId("account-save").click();

    const card = page.getByTestId("account-row").filter({ hasText: name });
    await expect(card).toBeVisible();
    const created = await waitForAccount(page, name);

    // 编辑回显：开关保持关闭，AppID/AuthCode 为空且不是必填。
    await card.getByTestId("account-edit").click();
    await expect(page.getByTestId("account-auth-required")).toHaveAttribute("aria-checked", "false");
    await expect(field(page, "account-app-id")).toHaveValue("");
    await expect(field(page, "account-auth-code")).toHaveValue("");
    await expect(page.getByTestId("account-auth-required-hint")).toContainText("可为空");
    await expect(page.getByTestId("account-auth-required-edit-hint")).toContainText("AppID 清空");
    await expect(
      page.locator(".n-form-item").filter({ hasText: "AuthCode" }).locator(".n-form-item-label__asterisk"),
    ).toHaveCount(0);

    // false→true 缺 AppID/AuthCode：前端直接中文提示，不发起 PUT。
    let putRequests = 0;
    page.on("request", (req) => {
      if (
        req.method() === "PUT" &&
        new URL(req.url()).pathname === `/api/accounts/${created.id}`
      ) {
        putRequests += 1;
      }
    });
    await page.getByTestId("account-auth-required").click();
    await expect(page.getByTestId("account-auth-required")).toHaveAttribute("aria-checked", "true");
    await expect(page.getByTestId("account-auth-required-hint")).toContainText("必填");
    await page.getByTestId("account-save").click();
    const alert = page.getByTestId("accounts-error");
    await expect(alert).toContainText("请填写");
    await expect(alert).toContainText("AppID");
    await expect(alert).toContainText("认证码");
    expect(putRequests).toBe(0);

    // 真实后端契约：只改开关、缺 AppID/AuthCode → 422 中文说明（不写入）。
    const missingAppId = await page.request.put(`/api/accounts/${created.id}`, {
      data: { auth_required: true },
    });
    expect(missingAppId.status()).toBe(422);
    const missingAppIdBody = (await missingAppId.json()) as { detail: string };
    expect(missingAppIdBody.detail).toContain("应用标识");
    expect(missingAppIdBody.detail).toContain("不能为空");

    const missingAuthCode = await page.request.put(`/api/accounts/${created.id}`, {
      data: { auth_required: true, app_id: "e2e_auth_app" },
    });
    expect(missingAuthCode.status()).toBe(422);
    const missingAuthCodeBody = (await missingAuthCode.json()) as { detail: string };
    expect(missingAuthCodeBody.detail).toContain("认证码");
    expect(missingAuthCodeBody.detail).toContain("不能为空");

    // 失败请求不得改变账号：仍是认证可选且 AppID 为空。
    const unchanged = await waitForAccount(page, name);
    expect(unchanged.auth_required).toBe(false);
    expect(unchanged.app_id).toBe("");
    await page.getByTestId("account-cancel").click();
  });
});
