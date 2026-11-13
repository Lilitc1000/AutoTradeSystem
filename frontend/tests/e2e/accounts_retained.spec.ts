/** E2E：W-MA-E 账号运行态与切换预检（mock 场景，按业务场景命名）。
 *
 *  覆盖：
 *  1. 账号页 ACTIVE/RETAINED/IDLE 三态 + retained_reasons 中文原因；
 *  2. admin 查看其他 owner 账号时只读（无“设为使用”/无“添加账号”）；
 *  3. 切换预检容量不足（MD_CAPACITY）阻断且不发起 activate；
 *  4. 旧账号有敞口时提示“继续在线保护”，不再要求切回旧账号。
 *
 *  账号/预检接口用 page.route mock；登录与 /status 走真实后端（run_e2e.sh 播种）。
 */
import { expect, test } from "@playwright/test";
import { installAccountsMock, mockAccount, type MockMe } from "./accounts_mock_helpers";
import { login } from "./e2e_helpers";

const ME: MockMe = { id: 91001, username: "e2e_mock_owner", role: "user" };

test.describe("账号页：运行态与切换预检（W-MA-E 场景）", () => {
  test.beforeEach(async ({ page }) => {
    await login(page);
  });

  test("ACTIVE / RETAINED / IDLE 三态并展示 retained_reasons 中文原因", async ({ page }) => {
    await installAccountsMock(page, {
      me: ME,
      accounts: [
        mockAccount({ id: 101, name: "当前使用账号", is_active: true, runtime_state: "ACTIVE" }),
        mockAccount({
          id: 102,
          name: "保护中账号",
          runtime_state: "RETAINED",
          retained_reasons: ["POSITION", "PROTECTIVE", "PENDING", "OPEN_ORDERS"],
        }),
        mockAccount({ id: 103, name: "未激活账号", runtime_state: "IDLE" }),
      ],
    });
    await page.goto("/accounts");
    await expect(page.getByRole("heading", { name: "交易账号", level: 1 })).toBeVisible();

    const activeCard = page.getByTestId("account-card").filter({ hasText: "当前使用账号" });
    const retainedCard = page.getByTestId("account-card").filter({ hasText: "保护中账号" });
    const idleCard = page.getByTestId("account-card").filter({ hasText: "未激活账号" });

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

    await expect(retainedCard.getByTestId("account-retained-reasons")).toHaveText(
      "保护原因：持仓、保护单、待执行信号、未完成委托",
    );
    // 非 RETAINED 不渲染保护原因行
    await expect(activeCard.getByTestId("account-retained-reasons")).toHaveCount(0);
    await expect(idleCard.getByTestId("account-retained-reasons")).toHaveCount(0);
  });

  test("admin 查看其他 owner：只读，无“设为使用”与“添加账号”", async ({ page }) => {
    const admin: MockMe = { id: 91002, username: "e2e_mock_admin", role: "admin" };
    const mock = await installAccountsMock(page, {
      me: admin,
      users: [
        { id: admin.id, username: admin.username, role: "admin" },
        { id: 92002, username: "other_owner", role: "user" },
      ],
      accounts: [
        mockAccount({ id: 201, name: "我的空闲账号", owner_id: admin.id, runtime_state: "IDLE" }),
        mockAccount({
          id: 202,
          name: "他人使用中账号",
          owner_id: 92002,
          is_active: true,
          runtime_state: "ACTIVE",
        }),
      ],
    });
    await page.goto("/accounts");
    await expect(page.getByRole("heading", { name: "交易账号", level: 1 })).toBeVisible();

    await page.getByTestId("account-owner-filter").click();
    const option = page
      .getByRole("option", { name: "other_owner" })
      .or(page.locator(".n-base-select-option").filter({ hasText: "other_owner" }));
    await option.first().click();

    const otherCard = page.getByTestId("account-card").filter({ hasText: "他人使用中账号" });
    await expect(otherCard).toBeVisible();
    // 他人 active 只按归属展示，绝不能出现切换入口
    await expect(otherCard.getByTestId("account-state")).toHaveText("其他用户使用中");
    await expect(otherCard.getByTestId("account-activate")).toHaveCount(0);
    // 查看他人作用域是只读：不允许在该作用域添加账号
    await expect(page.getByTestId("account-create")).toHaveCount(0);
    expect(mock.activateRequests, "查看他人账号不应触发切换").toHaveLength(0);
  });

  test("预检容量不足：中文阻断文案且不发起 activate", async ({ page }) => {
    const mock = await installAccountsMock(page, {
      me: ME,
      accounts: [
        mockAccount({ id: 111, name: "切换前账号", is_active: true, runtime_state: "ACTIVE" }),
        mockAccount({ id: 112, name: "容量目标账号", runtime_state: "IDLE" }),
      ],
      preflight: {
        capacity_ok: false,
        blocked_reason: "MD_CAPACITY",
        projected_md_sessions: 5,
        retained_after_switch: true,
      },
    });
    await page.goto("/accounts");

    await page
      .getByTestId("account-card")
      .filter({ hasText: "容量目标账号" })
      .getByTestId("account-activate")
      .click();

    const modal = page.locator(".n-modal").filter({ hasText: "切换交易账号" });
    await expect(modal).toBeVisible();
    const blocked = modal.getByTestId("account-switch-blocked");
    await expect(blocked).toContainText("行情会话容量不足，已阻断切换");
    await expect(blocked).toContainText("预计需要 5 个账号行情会话");
    await expect(blocked).toContainText("请先处理其他“保护中”账号");
    await expect(modal.getByTestId("account-switch-capacity")).toContainText("容量不足");
    // 阻断时不允许确认/转保护，只能关闭
    await expect(modal.getByTestId("account-switch-confirm")).toHaveCount(0);
    await expect(modal.getByTestId("account-switch-stop-instances")).toHaveCount(0);
    const close = modal.getByTestId("account-switch-blocked-close");
    await expect(close).toBeVisible();

    expect(mock.activateRequests, "容量阻断时不得发起 activate").toHaveLength(0);
    await close.click();
    await expect(modal).toBeHidden();
  });

  test("旧账号有敞口：提示继续在线保护，不阻断切换", async ({ page }) => {
    await installAccountsMock(page, {
      me: ME,
      accounts: [
        mockAccount({ id: 121, name: "旧持仓账号", is_active: true, runtime_state: "ACTIVE" }),
        mockAccount({ id: 122, name: "新目标账号", runtime_state: "IDLE" }),
      ],
      preflight: {
        current_positions_count: 2,
        current_orders_count: 1,
        current_protective_count: 1,
        current_pending_count: 1,
        retained_after_switch: true,
        retained_reasons: ["POSITION", "PROTECTIVE", "PENDING", "OPEN_ORDERS"],
        projected_md_sessions: 3,
        capacity_ok: true,
      },
    });
    await page.goto("/accounts");

    await page
      .getByTestId("account-card")
      .filter({ hasText: "新目标账号" })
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
      "3 个账号行情会话：容量充足",
    );

    const retained = modal.getByTestId("account-switch-retained");
    await expect(retained).toContainText("仍保持在线保护");
    await expect(retained).toContainText("持仓、保护单、待执行信号、未完成委托");
    await expect(retained).toContainText("持仓/挂单不会迁移到新账号");

    await expect(modal.getByTestId("account-switch-old-account-data")).toContainText(
      "旧账号仍有 2 个持仓 / 1 个挂单 / 1 个保护单 / 1 个待执行减仓信号",
    );
    await expect(modal.getByTestId("account-switch-old-account-data")).toContainText(
      "由旧账号继续在线保护",
    );
    await expect(modal.getByTestId("account-switch-confirm")).toHaveText("仍要切换");

    await modal.getByTestId("account-switch-cancel").click();
    await expect(modal).toBeHidden();
  });
});
