/** E2E：W-MA-E 切换成功后的 DRAINING / retained 结果展示（mock 场景）。
 *
 *  有活动实例时走“让实例转入保护并切换”，校验请求载荷 stop_instances=true，
 *  以及成功 toast 明确区分“实例转保护执行（DRAINING）”和“旧账号继续在线保护”。
 *  账号/预检/activate 全 mock，登录走真实后端；不产生真实账号或交易数据。
 */
import { expect, test } from "@playwright/test";
import { installAccountsMock, mockAccount, type MockMe } from "./accounts_mock_helpers";
import { login } from "./e2e_helpers";

const ME: MockMe = { id: 93001, username: "e2e_switch_owner", role: "user" };

test.describe("账号切换：DRAINING 与旧账号保留（W-MA-E 场景）", () => {
  test("成功后提示实例转保护执行、旧账号继续在线保护并刷新三态", async ({ page }) => {
    await login(page);
    const mock = await installAccountsMock(page, {
      me: ME,
      accounts: [
        mockAccount({
          id: 301,
          name: "旧账号",
          is_active: true,
          runtime_state: "ACTIVE",
          retained_reasons: ["POSITION"],
        }),
        mockAccount({ id: 302, name: "切换目标账号", runtime_state: "IDLE" }),
      ],
      preflight: {
        active_instances: [{ instance_id: "si-e2e-drain", status: "RUNNING" }],
        current_positions_count: 1,
        retained_after_switch: true,
        retained_reasons: ["POSITION"],
        projected_md_sessions: 2,
        capacity_ok: true,
      },
      activateResult: {
        draining_instance_ids: ["si-e2e-drain"],
        retained_previous_ids: [301],
      },
    });

    await page.goto("/accounts");
    await page
      .getByTestId("account-card")
      .filter({ hasText: "切换目标账号" })
      .getByTestId("account-activate")
      .click();

    const modal = page.locator(".n-modal").filter({ hasText: "切换交易账号" });
    await expect(modal).toBeVisible();
    await expect(modal.getByTestId("account-switch-active-instances")).toContainText(
      "有 1 个策略实例正在运行",
    );
    await expect(modal.getByTestId("account-switch-active-instances")).toContainText("DRAINING");

    await modal.getByTestId("account-switch-stop-instances").click();

    // 请求载荷：显式转保护（不是旧的“停止实例”语义）
    await expect
      .poll(() => mock.activateRequests.length, { message: "未发起 activate 请求" })
      .toBe(1);
    expect(mock.activateRequests[0]).toEqual({ id: 302, body: { stop_instances: true } });

    // 成功 toast 必须同时说明 DRAINING 与旧账号继续保护
    const toast = page.locator(".n-message").filter({ hasText: "策略实例已转入保护执行" });
    await expect(toast).toBeVisible();
    await expect(toast).toContainText("已切换激活交易账号");
    await expect(toast).toContainText("1 个策略实例已转入保护执行（DRAINING）");
    await expect(toast).toContainText("旧账号仍有敞口，将继续在线保护");
    await expect(toast).not.toContainText("已停止 1 个实例");

    // 刷新后按后端运行态展示：目标使用中，旧账号保护中并保留原因
    const targetCard = page.getByTestId("account-card").filter({ hasText: "切换目标账号" });
    const oldCard = page.getByTestId("account-card").filter({ hasText: "旧账号" });
    await expect(targetCard.getByTestId("account-state")).toHaveText("使用中");
    await expect(oldCard.getByTestId("account-state")).toHaveText("保护中");
    await expect(oldCard.getByTestId("account-retained-reasons")).toContainText("持仓");
    await expect(modal).toBeHidden();
  });
});
