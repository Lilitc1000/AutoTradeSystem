/** UI 验收分域 spec 共用工具：登录、固定激活账号、截图、临时策略创建/清理。
 *
 *  拆分自原 `ui_acceptance_offline.spec.ts`；4 个分域 spec 共享同一套编排，
 *  避免登录/激活/截图/清理逻辑重复。业务接口仍走真实后端（本文件不做 page.route mock）。
 *
 *  B2-UI-05：截图前统一激活 E2E-W3-A（缺省 B），保证同一批 UI 审计截图的账号上下文一致；
 *  这里只影响测试编排，不改变任何业务断言。
 */
import { expect, type Page } from "@playwright/test";
import { listAccounts, login, seedAccounts } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

export const SHOT_DIR = resolveShotDir(
  process.env.UI_ACCEPTANCE_SHOT_DIR ?? process.env.S02_SHOT_DIR,
  "ui-iu",
);

/** 等布局稳定后整页截图；截图名保持原验收文件名，便于回看历史证据。 */
export async function shot(page: Page, name: string): Promise<void> {
  await page.waitForTimeout(250);
  await page.screenshot({ path: `${SHOT_DIR}/${name}.png`, fullPage: true });
}

/** 激活种子账号 A（不存在时退化为 B），返回账号 id 供业务请求复用。 */
export async function activateSeededAccount(page: Page): Promise<number> {
  const accounts = await listAccounts(page);
  const { a, b } = seedAccounts(accounts);
  const target = a ?? b;
  expect(target, "E2E-W3 播种账号存在").toBeTruthy();
  const resp = await page.request.post(`/api/accounts/${target!.id}/activate`, { data: {} });
  expect(resp.ok(), `激活 E2E 账号 ${target!.id}`).toBeTruthy();
  return target!.id;
}

/** 登录并固定激活同一播种账号：所有分域 spec 的账号上下文一致（B2-UI-05）。
 *
 *  `activate` 只改后端状态，前端账号 store 不会收到通知；重新加载页面让它拉取
 *  激活账号，避免工作台直接停在“未激活账号”而看不到播种保护单。
 */
export async function loginWithSeededAccount(page: Page): Promise<number> {
  await login(page);
  const id = await activateSeededAccount(page);
  await page.reload();
  await expect(page.getByTestId("account-switcher")).not.toContainText("未激活账号");
  return id;
}

export interface TempStrategy {
  name: string;
  strategyId: string;
}

/** 创建自定义 CODE 临时策略（避开 seed 占用的模板；调用方 finally 中删除）。 */
export async function createTempCodeStrategy(page: Page): Promise<TempStrategy> {
  const name = `UI-IU 临时策略 ${Date.now()}`;
  const plan = {
    schema_version: 1,
    source: "custom_code",
    universe: { mode: "symbols", symbols: ["rb"] },
    timeframes: { execution: "1m", evaluation: ["15m"] },
    rules: [
      {
        id: "demo",
        name: "演示规则",
        summary: "UI-IU",
        execution: { timeframe: "1m", mode: "next_open" },
      },
    ],
  };
  const sourceCode = [
    "from futures_trading.strategy_sdk import Bar, CodeContext, Strategy",
    "",
    "class Demo(Strategy):",
    '    name = "demo"',
    '    supported_intervals = ("15m",)',
    "",
    "    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:",
    "        pass",
    "",
  ].join("\n");
  const created = await page.request.post("/api/strategies", {
    data: {
      name,
      mode: "CODE",
      plan,
      source_code: sourceCode,
      code: { entrypoints: { demo: "Demo" } },
      universe: ["rb"],
    },
  });
  if (!created.ok()) {
    console.log("create strategy status", created.status(), await created.text());
  }
  expect(created.ok(), "创建临时策略").toBeTruthy();
  const body = (await created.json()) as { strategy_id: string };
  return { name, strategyId: body.strategy_id };
}

/** 兜底清理：测试失败时策略可能仍在，删除失败不掩盖原始断言错误。 */
export async function deleteTempStrategy(page: Page, strategyId: string): Promise<void> {
  await page.request.delete(`/api/strategies/${strategyId}`).catch(() => undefined);
}
