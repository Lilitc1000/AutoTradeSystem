/** 离线补证（2026-11-22）：P2-02 / F-23 / F-24 真实浏览器 + 隔离栈真实后端。
 *
 *  分层：T3-隔离 lane（`autotrade_test` + `frontend_e2e`），真实后端业务接口；
 *  仅两处 page.route 用于“不真实成交/不真实启动”的请求截获：
 *   - POST /api/trading/orders、POST /api/trading/close-tasks：记录 payload 后返回成功，
 *     断言请求显式携带 account_id（P2-02），绝不真实下单/平仓；
 *   - GET /api/trading/positions：隔离栈无 CTP/持仓，用夹具让“平仓”入口可用；
 *   - POST /api/strategies/instances/{id}/start：延迟响应，验证 busy 禁用（F-24），
 *     避免真实拉起策略沙箱。
 *  其余账号/策略/实例/详情请求均走真实后端；策略/实例用例结束按 id 删除。
 */
import { expect, test, type Page } from "@playwright/test";
import { login, listAccounts } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

const SHOT_DIR = resolveShotDir(
  process.env.TRADING_SCOPE_SHOT_DIR ?? "/workspace/backend/data/acceptance/20261122/ui-iu2",
  "ui-iu2",
);

async function shot(page: Page, name: string): Promise<void> {
  await page.waitForTimeout(250);
  await page.screenshot({ path: `${SHOT_DIR}/${name}.png`, fullPage: true });
}

/* ---------------- P2-02：交易入口夹具 ---------------- */

async function mockExecutableQuote(page: Page): Promise<void> {
  const quote = {
    symbol: "rb",
    contract: "rb2701",
    ts: new Date().toISOString(),
    last: "3000",
    pre_settlement: "2990",
    change_pct: 0.33,
    open: "2995",
    high: "3010",
    low: "2985",
    volume: "100000",
    open_interest: "200000",
    bids: [
      ["2999", "8"],
      ["2998", "10"],
      ["2997", "21"],
      ["2996", "10"],
      ["2995", "17"],
    ],
    asks: [
      ["3001", "23"],
      ["3002", "13"],
      ["3003", "8"],
      ["3004", "16"],
      ["3005", "19"],
    ],
    depth_levels: 5,
    source: "ctp",
    quality: "executable",
    environment: "LIVE",
    change_base_source: "ctp",
    quote_unavailable_reason: null,
    live: true,
  };
  await page.route("**/api/market/quote?symbol=*", (route) => route.fulfill({ json: quote }));
}

async function mockBrokerPosition(page: Page): Promise<void> {
  const position = {
    id: 1,
    instance_id: "e2e-position",
    contract: "rb2701",
    symbol: "rb",
    direction: "LONG",
    quantity: "2",
    today_quantity: "2",
    yesterday_quantity: "0",
    avg_price: "3000",
    updated_at: new Date().toISOString(),
    account_id: null,
    source: "BROKER",
    float_pnl: "0",
    float_pnl_source: "BROKER",
  };
  await page.route("**/api/trading/positions*", (route) =>
    route.fulfill({
      json: {
        positions: [position],
        local_positions: [],
        broker_positions: [position],
        source: "BROKER",
        broker_available: true,
        broker_ok: true,
        broker_checked_at: null,
        account_id: null,
      },
    }),
  );
}

async function activateSeeded(page: Page, name: string): Promise<number> {
  const accounts = await listAccounts(page);
  const target = accounts.find((item) => item.name === name);
  expect(target, `seed 账号 ${name} 存在`).toBeTruthy();
  const resp = await page.request.post(`/api/accounts/${target!.id}/activate`, { data: {} });
  expect(resp.ok(), `激活 ${name}`).toBeTruthy();
  return target!.id;
}

test.describe.serial("P2-02 下单/平仓显式 account_id（真实后端 + 截获请求）", () => {
  test("P2-02a 无激活账号：禁用下单/平仓并提示，不发交易请求", async ({ page }) => {
    await login(page);
    const accounts = await listAccounts(page);
    expect(accounts.filter((item) => item.is_active).length, "隔离栈初始无激活账号").toBe(0);
    const tradePosts: string[] = [];
    page.on("request", (req) => {
      if (req.method() === "POST" && /\/api\/trading\/(orders|close-tasks)$/.test(req.url())) {
        tradePosts.push(req.url());
      }
    });
    await mockExecutableQuote(page);
    await page.goto("/market/rb");
    await expect(page.getByTestId("order-no-account")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("order-open-long")).toBeDisabled();
    await expect(page.getByTestId("order-open-short")).toBeDisabled();
    await expect(page.getByTestId("order-close")).toBeDisabled();
    await shot(page, "P2-02-no-account");
    expect(tradePosts).toEqual([]);
  });

  test("P2-02b 单账号开仓：POST /api/trading/orders 携带 account_id", async ({ page }) => {
    await login(page);
    const me = (await (await page.request.get("/api/auth/me")).json()) as { role?: string };
    expect(me.role, "E2E 播种账号为 admin").toBe("admin");
    const accountId = await activateSeeded(page, "E2E-W3-A");
    const payloads: Array<Record<string, unknown>> = [];
    await page.route("**/api/trading/orders", async (route) => {
      if (route.request().method() === "POST") {
        payloads.push(route.request().postDataJSON() as Record<string, unknown>);
        return route.fulfill({ json: { plans: [] } });
      }
      return route.continue();
    });
    await mockExecutableQuote(page);
    await page.goto("/market/rb");
    await expect(page.getByTestId("order-quantity")).toBeVisible({ timeout: 15_000 });
    await page.getByTestId("order-open-long").click();
    await expect(page.getByTestId("order-confirm-modal")).toBeVisible();
    await page.getByRole("button", { name: "确认提交" }).click();
    await expect.poll(() => payloads.length, { message: "开仓请求未发出" }).toBe(1);
    expect(payloads[0].account_id, "开仓显式 account_id").toBe(accountId);
    await expect(page.getByTestId("order-confirm-modal")).toBeHidden();
    await shot(page, "P2-02-open-account-id");
  });

  test("P2-02c 多账号平仓：切换后 close-tasks 携带新账号 account_id", async ({ page }) => {
    await login(page);
    const accountId = await activateSeeded(page, "E2E-W3-B");
    const payloads: Array<Record<string, unknown>> = [];
    await page.route("**/api/trading/close-tasks", async (route) => {
      if (route.request().method() === "POST") {
        payloads.push(route.request().postDataJSON() as Record<string, unknown>);
        return route.fulfill({
          status: 202,
          json: {
            accepted: true,
            task_id: "e2e-close-task",
            status: "ACCEPTED",
            plan_state: "PLANNED",
            contract: "rb2701",
            legs: [{ offset: "CLOSE", planned_quantity: "1" }],
          },
        });
      }
      return route.continue();
    });
    await mockExecutableQuote(page);
    await mockBrokerPosition(page);
    await page.goto("/market/rb");
    await expect(page.getByTestId("order-close")).toBeEnabled({ timeout: 15_000 });
    await page.getByTestId("order-close").click();
    await expect(page.getByTestId("order-confirm-modal")).toBeVisible();
    await page.getByRole("button", { name: "确认提交" }).click();
    await expect.poll(() => payloads.length, { message: "平仓请求未发出" }).toBeGreaterThan(0);
    expect(payloads[0].account_id, "平仓显式 account_id").toBe(accountId);
    await shot(page, "P2-02-close-account-id");
  });
});

/* ---------------- 策略夹具 ---------------- */

const CODE = [
  '"""E2E 策略：仅用于 UI 竞态/busy 验收，不启动真实交易链路。"""',
  "from futures_trading.strategy_sdk import Strategy, Context, Bar",
  "",
  "class Iu2Strategy(Strategy):",
  '    name = "e2e-iu2"',
  '    supported_intervals = ("15m",)',
  "    params_schema = {}",
  "",
  "    def on_bar(self, ctx: Context, bar: Bar) -> None:",
  "        return None",
].join("\n");

const PLAN = {
  schema_version: 1,
  source: "custom_code",
  universe: { mode: "symbols", symbols: ["rb"] },
  timeframes: { execution: "1m", evaluation: ["15m"] },
  rules: [
    {
      id: "demo",
      name: "E2E iu2",
      summary: "E2E only",
      execution: { timeframe: "1m", mode: "next_open" },
    },
  ],
};

async function createStrategy(page: Page, label: string): Promise<string> {
  const resp = await page.request.post("/api/strategies", {
    data: {
      name: `IU2 ${label} ${Date.now()}`,
      mode: "CODE",
      plan: PLAN,
      source_code: CODE,
      code: { entrypoints: { demo: "Iu2Strategy" } },
      params_schema: {},
      universe: ["rb"],
      params: {},
    },
  });
  expect(resp.status(), `创建策略失败：${await resp.text()}`).toBe(200);
  return ((await resp.json()) as { strategy_id: string }).strategy_id;
}

async function createInstance(
  page: Page,
  strategyId: string,
  capital = "1000000",
): Promise<string> {
  const resp = await page.request.post(
    `/api/strategies/${encodeURIComponent(strategyId)}/instances`,
    { data: { version: 1, capital_slice: capital } },
  );
  expect(resp.status(), `创建实例失败：${await resp.text()}`).toBe(200);
  return ((await resp.json()) as { instance_id: string }).instance_id;
}

async function cleanup(page: Page, strategyId: string, instanceIds: string[]): Promise<void> {
  for (const id of instanceIds) {
    await page.request.delete(`/api/strategies/instances/${encodeURIComponent(id)}`).catch(() => undefined);
  }
  await page.request.delete(`/api/strategies/${encodeURIComponent(strategyId)}`).catch(() => undefined);
}

/** SPA 同组件路由切换（不改业务代码）：让 skill 详情组件复用、watch 触发 load。 */
async function pushRoute(page: Page, path: string): Promise<void> {
  await page.evaluate((target) => {
    const root = document.querySelector("#app") as unknown as {
      __vue_app__?: {
        config: { globalProperties: { $router?: { push: (to: string) => Promise<unknown> } } };
      };
    };
    const router = root?.__vue_app__?.config.globalProperties.$router;
    if (!router) throw new Error("Vue router not found");
    return router.push(target);
  }, path);
}

test.describe("F-23 切换竞态（真实后端 + 延迟旧响应）", () => {
  test("旧策略 A 的迟到详情不覆盖后选中的策略 B", async ({ page }) => {
    await login(page);
    const nameA = `IU2 竞态A ${Date.now()}`;
    const nameB = `IU2 竞态B ${Date.now()}`;
    const a = await page.request.post("/api/strategies", {
      data: {
        name: nameA,
        mode: "CODE",
        plan: PLAN,
        source_code: CODE,
        code: { entrypoints: { demo: "Iu2Strategy" } },
        params_schema: {},
        universe: ["rb"],
        params: {},
      },
    });
    expect(a.status()).toBe(200);
    const sidA = ((await a.json()) as { strategy_id: string }).strategy_id;
    const b = await page.request.post("/api/strategies", {
      data: {
        name: nameB,
        mode: "CODE",
        plan: PLAN,
        source_code: CODE,
        code: { entrypoints: { demo: "Iu2Strategy" } },
        params_schema: {},
        universe: ["rb"],
        params: {},
      },
    });
    expect(b.status()).toBe(200);
    const sidB = ((await b.json()) as { strategy_id: string }).strategy_id;
    try {
      // 仅延迟 A 的真实详情响应（1.5s），B 正常返回。
      await page.route(new RegExp(`/api/strategies/${sidA}$`), async (route) => {
        if (route.request().method() === "GET") {
          await new Promise((resolve) => setTimeout(resolve, 1500));
        }
        await route.continue();
      });
      await page.goto(`/strategies/${sidB}`);
      await expect(page.locator(".strategy-detail .page-title")).toHaveText(nameB);
      const aRequest = page.waitForRequest(
        (req) => new URL(req.url()).pathname === `/api/strategies/${sidA}`,
      );
      await pushRoute(page, `/strategies/${sidA}`);
      await aRequest;
      await pushRoute(page, `/strategies/${sidB}`);
      await expect(page.locator(".strategy-detail .page-title")).toHaveText(nameB);
      await shot(page, "F23-switched-B");
      // 等 A 的迟到响应返回并超过 1.5s：不得覆盖 B。
      await page.waitForTimeout(2200);
      await expect(page.locator(".strategy-detail .page-title")).toHaveText(nameB);
      await expect(page.locator(".strategy-detail .page-title")).not.toHaveText(nameA);
      await shot(page, "F23-after-stale-A");
    } finally {
      await cleanup(page, sidA, []);
      await cleanup(page, sidB, []);
    }
  });
});

test.describe("F-24 busy 禁用（真实后端 + 延迟 start 响应）", () => {
  test("一个实例启动中：另一实例按钮禁用且不可重复提交", async ({ page }) => {
    await login(page);
    const sid = await createStrategy(page, "busy");
    const inst1 = await createInstance(page, sid, "1000000");
    const inst2 = await createInstance(page, sid, "1100000");
    const startUrls: string[] = [];
    try {
      // 延迟 2s 返回：小于请求层 15s 超时；页面内定时采样 busy 状态，
      // 避免 Playwright 命令在 route handler 挂起期间被串行阻塞。
      await page.route(/\/api\/strategies\/instances\/[^/]+\/start$/, async (route) => {
        startUrls.push(route.request().url());
        await new Promise((resolve) => setTimeout(resolve, 2000));
        await route.fulfill({
          status: 202,
          json: {
            instance_id: inst1,
            status: "STARTING",
            subscriptions: [],
            capital_slice: "1000000",
            param_version: 1,
          },
        });
      });
      await page.goto(`/strategies/${sid}`);
      await page.locator(".n-tabs-tab").filter({ hasText: "实例监控" }).click();
      const row1 = page.locator(".instance-row").filter({ hasText: inst1 });
      const row2 = page.locator(".instance-row").filter({ hasText: inst2 });
      await expect(row1).toBeVisible({ timeout: 15_000 });
      const btn1 = row1.getByRole("button", { name: "启动", exact: true });
      const btn2 = row2.getByRole("button", { name: "启动", exact: true });
      await expect(btn1).toBeEnabled();
      await expect(btn2).toBeEnabled();

      // 页面内采样（100ms×16）并在 500ms 再点两个实例按钮，验证重复提交。
      await page.evaluate(() => {
        const w = window as unknown as { __f24?: unknown[] };
        w.__f24 = [];
        const snapshot = () =>
          [...document.querySelectorAll(".instance-row")].map((row) => ({
            text: (row.textContent ?? "").slice(0, 40),
            buttons: [...row.querySelectorAll("button")].map((b) => ({
              text: (b.textContent ?? "").trim(),
              disabled: (b as HTMLButtonElement).disabled,
              cls: b.className,
              title: b.getAttribute("title"),
            })),
          }));
        const timer = window.setInterval(() => {
          w.__f24!.push({ t: Math.round(performance.now()), rows: snapshot() });
        }, 100);
        window.setTimeout(() => {
          for (const b of document.querySelectorAll<HTMLButtonElement>(".instance-row button")) {
            if ((b.textContent ?? "").trim() === "启动") b.click();
          }
        }, 500);
        window.setTimeout(() => window.clearInterval(timer), 1600);
      });

      await btn1.evaluate((el) => (el as HTMLButtonElement).click());
      await page.waitForTimeout(1900);
      const samples = (await page.evaluate(
        () => (window as unknown as { __f24?: unknown[] }).__f24 ?? [],
      )) as Array<{ t: number; rows: Array<{ buttons: Array<{ text: string; disabled: boolean; cls: string }> }> }>;
      await shot(page, "F24-busy");
      // 等待在途 start（含可能的重复请求）结束。
      await page.waitForTimeout(2600);
      await shot(page, "F24-restored");

      // 取 700–1500ms 的采样（首个请求仍在途）：两个实例的启动按钮都应 busy。
      const during = samples.filter((s) => s.t >= 700 && s.t <= 1500);
      const startButtons = during.flatMap((s) =>
        s.rows.flatMap((r) => r.buttons.filter((b) => b.text === "启动")),
      );
      const allBusy = startButtons.length > 0 &&
        startButtons.every((b) => b.disabled || /n-button--loading|n-button--disabled/.test(b.cls));
      console.log(
        "F24 evidence=",
        JSON.stringify({
          sampleCount: samples.length,
          duringCount: during.length,
          startButtons: startButtons.slice(0, 4),
          startRequests: startUrls.length,
        }),
      );
      expect(startButtons.length, "采样到启动按钮").toBeGreaterThan(0);
      expect(allBusy, "busy 期间两个实例按钮均禁用/loading").toBeTruthy();
      expect(startUrls.length, "busy 期间重复提交").toBe(1);
    } finally {
      await cleanup(page, sid, [inst1, inst2]);
    }
  });
});
