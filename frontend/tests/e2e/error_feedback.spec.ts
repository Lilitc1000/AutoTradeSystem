/** W12-A / S-12 定向 E2E：404、登录失败、SSE 错误、登出竞态、平仓失败文案。
 *
 *  平仓失败用 e2e_helpers 的 mock 交易接口（不依赖真实柜台）；SSE 错误用
 *  page.route 返回 401，验证前端停止重连并引导重新登录。
 */
import { expect, test } from "@playwright/test";
import {
  defaultMockState,
  installMock,
  login,
  mockAccount,
  USERNAME,
  PASSWORD,
} from "./e2e_helpers";

test.describe("S-12 404", () => {
  test("未知路径在外壳内显示图标/文案/当前路径，可返回总览", async ({ page }) => {
    await login(page);
    await page.goto("/definitely-not-a-route?from=e2e");

    await expect(page.getByTestId("not-found")).toBeVisible();
    await expect(page.getByTestId("not-found").getByRole("heading", { name: "页面不存在" })).toBeVisible();
    await expect(page.getByTestId("not-found-path")).toContainText("/definitely-not-a-route");
    // 仍在外壳内（导航可见），不是空白页
    await expect(page.getByRole("link", { name: /总览/ })).toBeVisible();

    await page.getByTestId("not-found-home").click();
    await expect(page).toHaveURL(/\/dashboard/);
  });
});

test.describe("S-12 登录失败", () => {
  test("错误密码：友好文案、无 API 原文、5s 自动消失", async ({ page }) => {
    test.skip(!USERNAME || !PASSWORD, "E2E_USERNAME/E2E_PASSWORD 未配置");
    await page.goto("/login");
    await page.getByPlaceholder("用户名").fill(USERNAME!);
    await page.getByPlaceholder("密码").fill("definitely-wrong-password");
    await page.getByRole("button", { name: "登录" }).click();

    const alert = page.getByTestId("login-error");
    await expect(alert).toBeVisible();
    await expect(alert).toContainText("用户名或密码错误");
    await expect(alert).toContainText("请检查用户名和密码");
    await expect(alert).not.toContainText("API /login");
    // 提交类错误 5s 自动消失
    await expect(alert).toBeHidden({ timeout: 8_000 });
  });
});

test.describe("S-12 SSE 错误", () => {
  test("401：停止自动重连并引导重新登录", async ({ page }) => {
    await login(page);
    // 精确匹配 API 路径：`**/api/stream*` 会误伤 Vite 的 /src/api/stream.ts 模块请求。
    await page.route(
      (url) => url.pathname === "/api/stream",
      (route) => route.fulfill({ status: 401, contentType: "text/plain", body: "unauthorized" }),
    );
    await page.goto("/dashboard");

    const alert = page.getByTestId("stream-error");
    await expect(alert).toBeVisible({ timeout: 12_000 });
    await expect(alert).toContainText("登录已失效");
    const action = page.getByTestId("stream-retry");
    await expect(action).toHaveText("重新登录");
  });
});

for (const item of [
  { status: 400, title: "实时订阅参数无效（400）", hint: "请刷新页面重试" },
  { status: 403, title: "无权订阅该实时频道（403）", hint: "请确认账号权限或切换回本人账号后重试" },
  { status: 404, title: "实时频道不存在或无权访问（404）", hint: "请刷新页面或切换账号后重试" },
]) {
  test.describe(`S-12 SSE ${item.status}`, () => {
    test("终止性错误给下一步并可手动重试", async ({ page }) => {
      await login(page);
      await page.route(
        (url) => url.pathname === "/api/stream",
        (route) => route.fulfill({ status: item.status, contentType: "text/plain", body: "rejected" }),
      );
      await page.goto("/dashboard");

      const alert = page.getByTestId("stream-error");
      await expect(alert).toBeVisible({ timeout: 12_000 });
      await expect(alert).toContainText(item.title);
      await expect(alert).toContainText(item.hint);
      await expect(page.getByTestId("stream-retry")).toHaveText("立即重试");
    });
  });
}

test.describe("S-12 平仓失败", () => {
  test("可平量不足：只 toast 品种 + 剩余手数，不显示 API 原文、5s 自动消失", async ({ page }) => {
    await login(page);
    // 等登录后的真实 dashboard 请求收尾，再安装 mock 并整页重载
    await page.waitForTimeout(500);
    const mock = await installMock(page, defaultMockState([mockAccount(101, "E2E-MOCK-A", true)]));
    mock.state.positionsByAccount[101] = [{ contract: "rb2701", direction: "LONG", quantity: "2" }];
    mock.state.closeTaskPostStatus = 400;
    mock.state.closeTaskPostDetail = {
      detail: {
        code: "CLOSE_INSUFFICIENT",
        message: "可平量不足：rb2701 LONG 柜台可平 0 手，本次平 2 手",
        context: { contract: "rb2701", remaining: "0" },
      },
    };

    await page.goto("/market/rb");
    await expect(page.getByTestId("order-close-long")).toBeVisible({ timeout: 15_000 });
    // F-10：详情页平仓确认后立即关闭，失败只 toast（不重开弹窗、不展示 API 原文）
    await page.getByTestId("order-close-long").click();
    await page.getByRole("button", { name: "确认提交" }).click();

    const toast = page.getByText("rb2701 平仓失败，剩余 0 手");
    await expect(toast).toBeVisible({ timeout: 5000 });
    await expect(toast).toBeHidden({ timeout: 8_000 });
    await expect(page.getByTestId("order-confirm-modal")).toBeHidden();
    await expect(page.getByText(/API \/api\/trading/)).toHaveCount(0);
  });
});

test.describe("S-12 登出竞态", () => {
  test("登出后回退：路由守卫保持未登录", async ({ page }) => {
    await login(page);
    await page.getByRole("button", { name: "退出" }).click();
    await expect(page).toHaveURL(/\/login/);

    // 回退触发守卫：user 已被清空，即使 browser history 里仍有业务页也不得进入
    await page.goBack();
    await expect(page).toHaveURL(/\/login/);
  });
});
