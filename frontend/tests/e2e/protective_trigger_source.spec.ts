/** CTP-E：保护单触发来源（CTP / TQ 回退）与未触发态展示。
 *
 *  mock 保护单列表，验证：
 *  - trigger_quote_source 正确映射；TQ 回退黄色标签；
 *  - ARMED 行显示「未触发」，不得显示「已触发」；
 *  - CRITICAL 原因说明可见（TD 不可用 / TQ 过期 / 无 CTP）。
 */
import { expect, test } from "@playwright/test";
import {
  defaultMockState,
  login,
  installMock,
  mockAccount,
  mockProtectiveRow,
  type MockProtectiveRow,
  openTradingDeskTab,
} from "./e2e_helpers";

const ACCOUNT_ID = 101;

test.describe("CTP-E 保护单触发来源", () => {
  test("ARMED 显示未触发；CTP/TQ 回退来源分别可见", async ({ page }) => {
    await login(page);
    const state = defaultMockState([mockAccount(ACCOUNT_ID, "E2E-PROT-SRC", true)]);
    state.protectiveOrders = [
      {
        ...mockProtectiveRow({ id: 1, contract: "rb2701", status: "ARMED" }),
        last_risk_rule: "PROTECTIVE_TD_UNAVAILABLE",
        last_risk_severity: "CRITICAL",
        last_risk_detail: "TD 健康检查失败，保持保护中不报单",
      },
      {
        ...mockProtectiveRow({
          id: 2,
          contract: "rb2702",
          status: "TRIGGERED",
          triggered_at: "2026-11-22T09:30:00",
        }),
        trigger_quote_source: "ctp",
        trigger_quote_ts: "2026-11-22T09:30:00",
        last_risk_rule: "PROTECTIVE_QUOTE_UNAVAILABLE",
        last_risk_severity: "HIGH",
        last_risk_detail: "无 CTP 且 TQ 已过期",
      },
      {
        ...mockProtectiveRow({
          id: 3,
          contract: "rb2703",
          status: "TRIGGERED",
          triggered_at: "2026-11-22T09:31:00",
        }),
        trigger_quote_source: "tq_fallback",
        trigger_quote_ts: "2026-11-22T09:31:00",
      },
      {
        ...mockProtectiveRow({
          id: 4,
          contract: "rb2704",
          status: "TRIGGERED",
          triggered_at: "2026-11-22T09:32:00",
        }),
        trigger_quote_source: null,
      },
      {
        ...mockProtectiveRow({
          id: 5,
          contract: "rb2705",
          status: "FILLED",
          triggered_at: "2026-11-22T09:33:00",
        }),
        trigger_quote_source: "tq_fallback",
        last_risk_rule: "PROTECTIVE_FALLBACK_REJECTED",
        severity: "HIGH",
        detail: "TQ 过期/合约不符/已收盘",
      },
    ] satisfies MockProtectiveRow[];
    await installMock(page, state);
    // mock 安装后整页重载，账号上下文才切到 mock 账号（Tab 切换不重载 store）。
    await page.goto("/dashboard");
    await openTradingDeskTab(page, "protective");

    const rows = page.getByTestId("protective-row");
    await expect(rows).toHaveCount(5);

    // ARMED：状态为保护中，触发来源为未触发（不得显示已触发）；CRITICAL 原因可见
    const armed = rows.nth(0);
    await expect(armed).toContainText("保护中");
    await expect(armed.getByTestId("protective-trigger-source")).toHaveText("未触发");
    await expect(armed).not.toContainText("已触发");
    await expect(armed.getByTestId("protective-risk-reason")).toBeVisible();
    await expect(armed.getByTestId("protective-risk-reason")).toContainText("TD 不可用");
    await expect(armed.getByTestId("protective-risk-reason")).toContainText("CRITICAL");
    await expect(armed.getByTestId("protective-risk-reason")).toContainText("TD 健康检查失败");

    await expect(rows.nth(1).getByTestId("protective-trigger-source")).toContainText("CTP");
    await expect(rows.nth(1).getByTestId("protective-risk-reason")).toContainText("无 CTP / TQ 过期");
    await expect(rows.nth(2).getByTestId("protective-trigger-source")).toContainText("TQ 回退");

    // 已触发但来源缺失：不得显示未触发
    const missing = rows.nth(3);
    await expect(missing.getByTestId("protective-trigger-source")).toHaveText("来源未记录");
    await expect(missing.getByTestId("protective-trigger-source")).not.toContainText("未触发");

    // 兼容 severity/detail 兜底字段
    await expect(rows.nth(4).getByTestId("protective-risk-reason")).toContainText("TQ 回退被拒");
    await expect(rows.nth(4).getByTestId("protective-risk-reason")).toContainText("HIGH");

    // CRITICAL 原因说明（TD 不可用 / TQ 过期 / 无 CTP）
    await expect(page.getByTestId("protective-source-hint")).toContainText("TD 不可用");
    await expect(page.getByTestId("protective-source-hint")).toContainText("TQ 过期");
    await expect(page.getByTestId("protective-source-hint")).toContainText("无 CTP");
    await expect(page.getByTestId("protective-source-hint")).toContainText("来源未记录");
  });
});
