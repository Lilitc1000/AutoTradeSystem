/** R-01/R-03 策略详情编辑器：源码/历史预览必须是 CodeMirror，参数按 schema 结构化渲染。
 *
 *  前端路由与策略/实例数据用 page.route mock，登录走 E2E 播种账号；
 *  这里只验证页面结构与只读语义，不保存版本、不触发运行检查（dry-run 属 2-B/2-C）。
 */
import { expect, test, type Locator, type Page } from "@playwright/test";
import { join } from "node:path";
import { login } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

const SHOT_DIR = process.env.UI_SHOT_DIR
  ? resolveShotDir(process.env.UI_SHOT_DIR, "strategy-editor")
  : null;

async function shot(page: Page, name: string): Promise<void> {
  if (!SHOT_DIR) return;
  await page.screenshot({ path: join(SHOT_DIR, `${name}.png`), fullPage: true, animations: "disabled" });
}

/** 超长 import 行：必须靠换行完整可见，而不是在右边界静默截断（UI 审 P1-1）。 */
const LONG_LINE_TAIL = "END_OF_LONG_SOURCE_LINE";
const LONG_SOURCE_LINE =
  "from futures_trading.strategy_sdk import Strategy, Context, Bar  # " +
  "long_import_comment_".repeat(12) +
  LONG_LINE_TAIL;

const CODE_SOURCE = [
  LONG_SOURCE_LINE,
  "",
  "class MainRule(Strategy):",
  "    def on_bar(self, ctx: Context, bar: Bar) -> None:",
  "        ctx.set_phase(\"观察\")",
].join("\n");

/** 读取长行折行后的视觉行几何：每个视觉行的最左起点（用于验证悬挂缩进 B2-UI-02）。 */
async function readWrappedIndent(
  container: Locator,
  marker: string,
): Promise<{ visualLines: { left: number; top: number }[]; tailOnFirstVisualLine: boolean; fontSize: number }> {
  // 等 Web 字体与弹窗展开动画结束再量几何：字体未就绪时字符宽度是 fallback 值；
  // Naive UI 弹窗打开时有 scale 过渡，动画中途量到的 rect 会被整体缩放（B2-UI-02 实测踩坑）。
  await container.page().evaluate(async () => {
    await document.fonts.ready;
    await Promise.race([
      Promise.all(document.getAnimations().map((animation) => animation.finished.catch(() => undefined))),
      new Promise<void>((resolve) => setTimeout(resolve, 2000)),
    ]);
  });
  return container.locator(".cm-line").first().evaluate((el, tailMarker) => {
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    const nodes: Text[] = [];
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      nodes.push(node as Text);
    }
    const full = nodes.map((node) => node.data).join("");
    const rectAt = (index: number) => {
      let acc = 0;
      for (const textNode of nodes) {
        const end = acc + textNode.data.length;
        if (index < end) {
          const range = document.createRange();
          range.setStart(textNode, index - acc);
          range.setEnd(textNode, index - acc + 1);
          const box = range.getBoundingClientRect();
          return { left: box.left, top: box.top };
        }
        acc = end;
      }
      return null;
    };
    // 逐字符取 rect，按视觉行 top 分组，取每组最左起点——折行续行没有独立元素，
    // 只能这样拿到「续行起点」，直接测 tail 标记位置会把行内偏移误当成缩进。
    const minLeftByTop = new Map<number, number>();
    for (let index = 0; index < full.length; index += 1) {
      const box = rectAt(index);
      if (!box) continue;
      const key = Math.round(box.top);
      const current = minLeftByTop.get(key);
      if (current === undefined || box.left < current) minLeftByTop.set(key, box.left);
    }
    const visualLines = [...minLeftByTop.entries()]
      .sort((a, b) => a[0] - b[0])
      .map(([top, left]) => ({ left, top }));
    const tailBox = full.indexOf(tailMarker) >= 0 ? rectAt(full.indexOf(tailMarker)) : null;
    const firstTop = visualLines[0]?.top ?? null;
    const tailOnFirstVisualLine = tailBox !== null && firstTop !== null && Math.abs(tailBox.top - firstTop) < 2;
    const fontSize = parseFloat(getComputedStyle(el).fontSize) || 12;
    return { visualLines, tailOnFirstVisualLine, fontSize };
  }, marker);
}

/** 真实浏览器验证：长行文本完整在 DOM 中，且编辑器无横向溢出（lineWrapping 生效）；
 *  并断言折行后的续行相对首行有约 2ch 悬挂缩进（B2-UI-02），行号/高亮不变。 */
async function expectLongLineFullyViewable(container: Locator): Promise<void> {
  await expect(container.locator(".cm-line").first()).toContainText(LONG_LINE_TAIL);
  const overflow = await container
    .locator(".cm-scroller")
    .evaluate((el) => el.scrollWidth - el.clientWidth);
  expect(overflow).toBeLessThanOrEqual(2);

  const geo = await readWrappedIndent(container, LONG_LINE_TAIL);
  // 长行必须折成多个视觉行，且 tail 不落在第一视觉行。
  expect(geo.visualLines.length).toBeGreaterThanOrEqual(2);
  expect(geo.tailOnFirstVisualLine).toBe(false);
  // 续行起点应相对首行右移约 1.2em（mono 下约 2ch）；过小=没缩进，过大=首行也被误缩进。
  const indent = geo.visualLines[1].left - geo.visualLines[0].left;
  expect(indent).toBeGreaterThanOrEqual(geo.fontSize * 1.0);
  expect(indent).toBeLessThanOrEqual(geo.fontSize * 1.5);
}

const PARAM_SCHEMA = {
  fast_window: { type: "int", label: "快线周期", default: 10, min: 2, max: 60 },
  ratio: { type: "float", label: "仓位比例", default: 0.5, min: 0, max: 1 },
  enabled: { type: "boolean", label: "启用过滤", default: true },
  mode: { type: "enum", label: "模式", default: "trend", options: ["trend", "range"] },
  note: { type: "string", label: "备注", default: "x" },
};

const PARAMS = { fast_window: 10, ratio: 0.5, enabled: true, mode: "trend", note: "x" };

const PLAN = {
  schema_version: 1,
  source: "custom_code",
  universe: { mode: "symbols", symbols: ["rb"] },
  timeframes: { execution: "1m", evaluation: ["15m"] },
  rules: [
    { id: "main", name: "主规则", summary: "主规则", execution: { timeframe: "1m", mode: "next_open" } },
  ],
};

const VERSION = {
  version: 1,
  kind: "CODE",
  params: PARAMS,
  code: CODE_SOURCE,
  code_hash: "abcdef1234567890",
  params_schema: PARAM_SCHEMA,
  changelog: "初始版本",
  created_at: "2026-11-15T09:00:00",
  plan_source: "custom_code",
  code_entrypoints: { main: "MainRule" },
  runnable: true,
  plan: PLAN,
};

const DETAIL = {
  id: 1,
  strategy_id: "editor-strat",
  name: "编辑器策略",
  type: "USER",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-15T09:00:00",
  current_version: 1,
  kind: "CODE",
  runnable: true,
  plan_source: "custom_code",
  plan_schema_version: 1,
  plan_hash: "abcdef1234567890",
  compiled_hash: "1234567890abcdef",
  plan: PLAN,
  ir: null,
  rules: [
    {
      id: "main",
      name: "主规则",
      summary: "主规则",
      enabled: true,
      execution: { timeframe: "1m", mode: "next_open" },
      evaluate_on: ["15m"],
      timeframes: ["15m"],
      symbols: null,
      actions: ["OPEN"],
      state_count: null,
      chain: null,
    },
  ],
  rule_chain: [],
  code: CODE_SOURCE,
  params_schema: PARAM_SCHEMA,
  versions: [VERSION],
  code_entrypoints: { main: "MainRule" },
  risk_limits: { max_symbol_margin_pct: "0.30", max_total_margin_pct: "0.90" },
  risk_source: "version",
  risk_editable: true,
};

const RUNNING_INSTANCE = {
  instance_id: "inst-editor-1",
  strategy_pk: 1,
  strategy_version_pk: 1,
  param_version: 1,
  account_id: null,
  execution_environment: null,
  bound_at: null,
  status: "RUNNING",
  subscriptions: [{ symbol: "rb", interval: "15m" }],
  capital_slice: "1000000",
  slice_peak: "0",
  daily_pnl: "0",
  state: {},
  last_bar_ts: null,
  last_heartbeat_at: null,
  last_error: null,
  created_at: "2026-11-15T09:00:00",
  updated_at: "2026-11-15T10:00:00",
};

interface MockState {
  instances: unknown[];
  riskEditable: boolean;
}

async function installMocks(page: Page, state: MockState): Promise<void> {
  await page.route(/\/api\/accounts$/, async (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { accounts: [] } });
    return route.continue();
  });
  await page.route(/\/api\/rolls(?:\/.*)?$/, async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/rolls") return route.fulfill({ json: { rolls: [] } });
    return route.fulfill({ json: { legs: [], events: [], risks: [] } });
  });
  await page.route(/\/api\/strategies\/instances$/, (route) =>
    route.fulfill({ json: { instances: state.instances } }),
  );
  await page.route(/\/api\/strategies\/editor-strat$/, (route) =>
    route.fulfill({ json: { ...DETAIL, risk_editable: state.riskEditable } }),
  );
}

test.describe("策略详情编辑器（R-01/R-03）", () => {
  test("源码与历史预览为 CodeMirror，参数四类只显示 label", async ({ page }) => {
    await login(page);
    await installMocks(page, { instances: [], riskEditable: true });
    await page.goto("/strategies/editor-strat");

    await page.locator(".n-tabs-tab").filter({ hasText: "源码" }).click();
    const editor = page.getByTestId("strategy-code");
    await expect(editor.locator(".cm-editor")).toBeVisible();
    // 行号由 CodeMirror gutters 提供（R-01 高亮/行号/缩进）。
    await expect(editor.locator(".cm-gutters")).toBeVisible();
    await expect(editor.locator(".cm-content")).toContainText("class MainRule");
    await expect(editor.locator(".cm-content")).toHaveAttribute("contenteditable", "true");
    // P1-1：超长行必须换行完整可见，不能只在右边界截断且看不到横向滚动。
    await expectLongLineFullyViewable(editor);
    // 不得再出现源码 textarea。
    await expect(page.locator('textarea[data-testid="strategy-code"]')).toHaveCount(0);
    await expect(editor.locator("textarea")).toHaveCount(0);
    await shot(page, "01-strategy-source-1440");

    // 历史版本预览只读 CodeMirror，仍保留 version-code-content 语义。
    await page.getByTestId("version-code-preview").first().click();
    const preview = page.getByTestId("version-code-content");
    await expect(preview.locator(".cm-editor")).toBeVisible();
    await expect(preview.locator(".cm-content")).toContainText("class MainRule");
    await expect(preview.locator(".cm-content")).toHaveAttribute("contenteditable", "false");
    await expectLongLineFullyViewable(preview);
    await shot(page, "02-strategy-version-preview-1440");
    await page.getByRole("button", { name: "关闭" }).last().click();

    // 参数：int/float/bool/enum/text 四类结构化控件，只显示中文 label。
    await page.locator(".n-tabs-tab").filter({ hasText: "参数" }).click();
    const form = page.getByTestId("strategy-param-form");
    await expect(form).toBeVisible();
    for (const control of ["int", "float", "bool", "enum", "string"]) {
      await expect(form.locator(`[data-control="${control}"]`)).toHaveCount(1);
    }
    await expect(form).toContainText("快线周期");
    await expect(form).toContainText("仓位比例");
    await expect(form).toContainText("启用过滤");
    await expect(form).toContainText("模式");
    await expect(form).toContainText("备注");
    await expect(form).not.toContainText("fast_window");
    await expect(form).not.toContainText("ratio");
    await expect(form).not.toContainText("enabled");
    await expect(form.locator("textarea")).toHaveCount(0);
    await shot(page, "03-strategy-params-1440");
  });

  test("运行中实例出现后源码编辑器动态只读", async ({ page }) => {
    await login(page);
    const state: MockState = { instances: [], riskEditable: true };
    await installMocks(page, state);
    await page.goto("/strategies/editor-strat");

    await page.locator(".n-tabs-tab").filter({ hasText: "源码" }).click();
    const content = page.getByTestId("strategy-code").locator(".cm-content");
    await expect(content).toBeVisible();
    await expect(content).toHaveAttribute("contenteditable", "true");

    // 实例变为 RUNNING + risk_editable=false 后刷新：只读必须动态生效，不能靠重建组件。
    state.instances = [RUNNING_INSTANCE];
    state.riskEditable = false;
    await page.getByRole("button", { name: "刷新", exact: true }).click();
    await expect(page.getByText(/运行中实例存在/).first()).toBeVisible();
    await expect(content).toHaveAttribute("contenteditable", "false");
    await expectLongLineFullyViewable(page.getByTestId("strategy-code"));
    // 运行中状态：保存只能作为次要操作，停止实例是唯一主操作。
    await expect(page.getByTestId("save-version")).not.toHaveClass(/n-button--primary-type/);
    await expect(page.getByTestId("stop-all")).toBeVisible();
    await expect(page.getByTestId("start-all")).toHaveCount(0);
    await shot(page, "04-strategy-source-readonly-1440");
  });
});
