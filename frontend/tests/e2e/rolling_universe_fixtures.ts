/** 自动跟踪品种范围 E2E 共享夹具：真实浏览器 + 仅业务接口 route mock。
 *  与单测共用纯数据实例名单夹具；这里补充策略详情、回测任务与逐日名单样例。
 */
import { mkdirSync } from "node:fs";
import { expect, type Page } from "@playwright/test";
import type { RollingUniversePolicy } from "../../src/lib/rollingUniverse";
import { ruUniverseFixture } from "../helpers/rolling_universe_fixtures";

/** UI 审计截图：仅当 UI_SHOT_DIR 存在时写入该目录；未设置时全部为 no-op。 */
const RU_E2E_SHOT_DIR = process.env.UI_SHOT_DIR?.trim() || null;

export const RU_E2E_VIEWPORTS = [
  { label: "1440", width: 1440, height: 900 },
  { label: "760", width: 760, height: 900 },
] as const;

export const RU_E2E_AUDIT_VIEWPORTS = [
  { label: "1440", width: 1440, height: 900 },
  { label: "900", width: 900, height: 900 },
  { label: "760", width: 760, height: 900 },
] as const;

interface ShotOptions {
  /** 长页用“加高视口”截图，避免 fullPage 对 sticky 顶栏/底栏产生重复或中段遮挡。 */
  tall?: boolean;
  /** 是否整页截图（默认 true）；false 仅截当前视口，用于“扫描禁用”等聚焦态。 */
  fullPage?: boolean;
}

export async function ruE2eShot(page: Page, name: string, options: ShotOptions = {}): Promise<void> {
  if (!RU_E2E_SHOT_DIR) return;
  mkdirSync(RU_E2E_SHOT_DIR, { recursive: true });
  const before = page.viewportSize();
  let resized = false;
  if (options.tall && before) {
    const height = await page.evaluate(() => Math.max(document.documentElement.scrollHeight, document.body.scrollHeight, window.innerHeight));
    if (height > before.height) {
      await page.setViewportSize({ width: before.width, height });
      resized = true;
      const settled = await page.evaluate(() => Math.max(document.documentElement.scrollHeight, document.body.scrollHeight, window.innerHeight));
      if (settled > height) await page.setViewportSize({ width: before.width, height: settled });
    }
  }
  // 先回到页首：避免点击/滚动后 fullPage 在滚动偏移处重绘 sticky 顶栏/底栏。
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.waitForTimeout(260);
  await page.screenshot({
    path: `${RU_E2E_SHOT_DIR}/${name}.png`,
    fullPage: options.tall ? false : (options.fullPage ?? true),
  });
  if (resized && before) await page.setViewportSize(before);
}

/** 同一状态按 1440 / 760 各拍一张，拍完恢复原视口（不干扰后续交互）。 */
export async function ruE2eShotBoth(page: Page, base: string, options: ShotOptions = {}): Promise<void> {
  if (!RU_E2E_SHOT_DIR) return;
  const before = page.viewportSize();
  for (const viewport of RU_E2E_VIEWPORTS) {
    await page.setViewportSize({ width: viewport.width, height: viewport.height });
    await ruE2eShot(page, `${base}-${viewport.label}`, options);
  }
  if (before) await page.setViewportSize(before);
}

export async function ruE2eShotAt(page: Page, name: string, size: { width: number; height: number }, options: ShotOptions = {}): Promise<void> {
  if (!RU_E2E_SHOT_DIR) return;
  const before = page.viewportSize();
  await page.setViewportSize(size);
  await ruE2eShot(page, name, options);
  if (before) await page.setViewportSize(before);
}

/** 切换明暗主题（顶部主题开关：当前主题文案点击后切到另一主题）。 */
async function ruE2eSetTheme(page: Page, theme: "dark" | "light"): Promise<void> {
  const html = page.locator("html");
  if ((await html.getAttribute("data-theme")) === theme) return;
  const current = await html.getAttribute("data-theme");
  const label = current === "light" ? "亮色" : "暗色";
  await page.locator(".topbar").getByText(label, { exact: true }).click();
  await expect(html).toHaveAttribute("data-theme", theme);
  // Naive UI 控件颜色有 0.3s 过渡；截图前等双 rAF + 稳定窗，避免截到暗→亮中间态。
  await page.evaluate(async () => {
    await new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
  });
  await page.waitForTimeout(900);
}

/** 新增面板暗/亮主题各一张 1440 截图；拍完恢复原主题/视口。 */
export async function ruE2eThemeShots(page: Page, base: string, options: ShotOptions = {}): Promise<void> {
  if (!RU_E2E_SHOT_DIR) return;
  const before = page.viewportSize();
  const original = await page.locator("html").getAttribute("data-theme");
  await page.setViewportSize({ width: 1440, height: 900 });
  for (const theme of ["dark", "light"] as const) {
    await ruE2eSetTheme(page, theme);
    await ruE2eShot(page, `${base}-theme-${theme}-1440`, options);
  }
  if (original === "dark" || original === "light") await ruE2eSetTheme(page, original);
  if (before) await page.setViewportSize(before);
}

export const RU_E2E_POLICY: RollingUniversePolicy = {
  mode: "auto_turnover",
  eligibility_groups: ["RETAIL", "GATE_100K"],
  window_trading_days: 20,
  min_avg_turnover_yuan: 2_000_000_000,
  evaluation: "after_close",
  effective: "next_trading_day_first_session",
  removed_policy: "exit_only",
};

export const RU_E2E_INSTRUMENTS = {
  instruments: [
    { symbol: "rb", name: "螺纹钢", exchange: "SHFE", liquidity_group: "RETAIL", default_selected: true },
    { symbol: "i", name: "铁矿石", exchange: "DCE", liquidity_group: "GATE_100K", default_selected: false },
    { symbol: "hc", name: "热轧卷板", exchange: "SHFE", liquidity_group: "RETAIL", default_selected: true },
  ],
  liquidity_meta: { stale: false, default_symbols: ["rb", "hc"] },
};

/** 配额截取场景的原始合格名单（12 个，按日均成交额从高到低）；预览按单实例上限 10 截取前 10 个。 */
const RU_E2E_MEMBER_LIMIT = 10;
const RU_E2E_QUOTA_MEMBERS = [
  { symbol: "i", name: "铁矿石", avg_turnover_yuan: "123456000000" },
  { symbol: "hc", name: "热轧卷板", avg_turnover_yuan: "30000000000" },
  { symbol: "cu", name: "沪铜", avg_turnover_yuan: "8205000000" },
  { symbol: "rb", name: "螺纹钢", avg_turnover_yuan: "4489000000" },
  { symbol: "al", name: "沪铝", avg_turnover_yuan: "3152000000" },
  { symbol: "zn", name: "沪锌", avg_turnover_yuan: "1804000000" },
  { symbol: "jm", name: "焦煤", avg_turnover_yuan: "963000000" },
  { symbol: "ni", name: "沪镍", avg_turnover_yuan: "887000000" },
  { symbol: "sn", name: "沪锡", avg_turnover_yuan: "765000000" },
  { symbol: "ag", name: "沪银", avg_turnover_yuan: "652000000" },
  { symbol: "au", name: "沪金", avg_turnover_yuan: "589000000" },
  { symbol: "cf", name: "棉花", avg_turnover_yuan: "421000000" },
] as const;

export function ruE2ePreview(policy: Record<string, unknown>, options: { empty?: boolean; stale?: boolean; quota?: boolean } = {}): Record<string, unknown> {
  const groups = (policy.eligibility_groups as string[] | undefined) ?? ["RETAIL"];
  const gate = groups.includes("GATE_100K");
  const baseMembers = gate
    ? [
        { symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" },
        { symbol: "i", name: "铁矿石", group: "GATE_100K", avg_turnover_yuan: "123456000000" },
      ]
    : [
        { symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" },
        { symbol: "hc", name: "热轧卷板", group: "RETAIL", avg_turnover_yuan: "30000000000" },
      ];
  const quotaMembers = RU_E2E_QUOTA_MEMBERS.map((item, index) => ({
    ...item,
    group: gate && index % 4 === 0 ? "GATE_100K" : "RETAIL",
  }));
  // 合格总数（未受配额限制）与当前用户单实例上限；默认仅 2 个合格时不触发截取摘要。
  const qualifiedMembers = options.empty ? [] : options.quota ? quotaMembers : baseMembers;
  // 真实后端按配额截取 preview.members，counts 与 qualified_member_count 保留全量。
  const members = options.quota ? qualifiedMembers.slice(0, RU_E2E_MEMBER_LIMIT) : qualifiedMembers;
  const exclusions = options.empty
    ? []
    : options.quota
      ? [
          { symbol: "j", name: "焦炭", reason_code: "INSUFFICIENT_HISTORY" },
          { symbol: "ru", name: "橡胶", reason_code: "INSUFFICIENT_HISTORY" },
        ]
      : [{ symbol: "j", name: "焦炭", reason_code: "INSUFFICIENT_HISTORY" }];
  return {
    policy,
    policy_hash: "c".repeat(64),
    as_of_trading_day: "2026-12-25",
    effective_trading_day: "2026-12-28",
    evaluated_at: "2026-12-25T14:02:11",
    source: "computed",
    members,
    exclusions,
    counts: {
      registered: options.quota ? 16 : 4,
      evaluated: options.quota ? 14 : options.empty ? 2 : 3,
      members: qualifiedMembers.length,
      excluded: exclusions.length,
    },
    member_limit: RU_E2E_MEMBER_LIMIT,
    qualified_member_count: qualifiedMembers.length,
    ...(options.stale ? { stale: true } : {}),
  };
}

export function ruE2eAutoDetail(options: { strategyId?: string; policy?: Record<string, unknown> } = {}): Record<string, unknown> {
  const strategyId = options.strategyId ?? "e2e-auto-strat";
  const policy = options.policy ?? { ...RU_E2E_POLICY };
  const rules = [
    {
      id: "main",
      name: "主规则",
      summary: "15m 均线上穿开多",
      enabled: true,
      execution: { timeframe: "1m", mode: "next_open" },
      evaluate_on: ["15m"],
      timeframes: ["15m"],
      symbols: null,
      actions: ["OPEN"],
      state_count: null,
      chain: null,
    },
  ];
  const autoPlan = {
    schema_version: 1,
    source: "form_generated",
    universe: policy,
    timeframes: { execution: "1m", evaluation: ["15m"] },
    rules: [{ id: "main", name: "主规则", summary: "15m 均线上穿开多", execution: { timeframe: "1m", mode: "next_open" } }],
  };
  const manualPlan = { ...autoPlan, universe: { mode: "symbols", symbols: ["rb"] } };
  const baseVersion = {
    kind: "IR",
    params: {},
    code: "",
    code_hash: null,
    params_schema: {},
    ir: { schema_version: 1, rules: [] },
    ir_schema_version: 1,
    compiled_hash: "2222222222222222",
    plan_schema_version: 1,
    plan_source: "form_generated",
    runnable: true,
    rules,
    rule_chain: ["主规则"],
  };
  const manualVersion = {
    ...baseVersion,
    version: 1,
    plan: manualPlan,
    plan_hash: "1111111111111111",
    changelog: "初始手动版本",
    created_at: "2026-11-15T09:00:00",
    universe_mode: "symbols",
    universe_policy: null,
  };
  const autoVersion = {
    ...baseVersion,
    version: 2,
    plan: autoPlan,
    plan_hash: "3333333333333333",
    policy_hash: "4444444444444444",
    dynamic_required_data: true,
    changelog: "切换自动跟踪",
    created_at: "2026-12-20T09:00:00",
    universe_mode: "auto_turnover",
    universe_policy: policy,
  };
  return {
    id: 42,
    strategy_id: strategyId,
    name: "E2E 自动跟踪策略",
    type: "USER",
    owner_id: 1,
    owner_username: "e2e_admin",
    universe: [],
    status: "ACTIVE",
    created_at: "2026-11-15T09:00:00",
    current_version: 2,
    kind: "IR",
    runnable: true,
    universe_mode: "auto_turnover",
    universe_policy: policy,
    policy_hash: "4444444444444444",
    dynamic_required_data: true,
    plan: autoPlan,
    plan_schema_version: 1,
    plan_hash: "3333333333333333",
    plan_source: "form_generated",
    ir: { schema_version: 1, rules: [] },
    ir_schema_version: 1,
    compiled_hash: "2222222222222222",
    versions: [manualVersion, autoVersion],
    rules,
    rule_chain: ["主规则"],
    code: "",
    params_schema: {},
    code_entrypoints: {},
    risk_limits: { max_symbol_margin_pct: "0.30", max_total_margin_pct: "0.90" },
    risk_source: "version",
    risk_editable: true,
  };
}

export const RU_E2E_BRIEF = {
  id: 42,
  strategy_id: "e2e-auto-strat",
  name: "E2E 自动跟踪策略",
  type: "USER",
  universe: [],
  status: "ACTIVE",
  created_at: "2026-12-20T09:00:00",
  current_version: 2,
  kind: "IR",
  runnable: true,
};

export const RU_E2E_INSTANCE = {
  instance_id: "inst-auto",
  strategy_pk: 42,
  strategy_version_pk: 2,
  param_version: 2,
  account_id: null,
  execution_environment: null,
  bound_at: null,
  status: "RUNNING",
  subscriptions: [
    { symbol: "rb", interval: "15m" },
    { symbol: "hc", interval: "15m" },
  ],
  capital_slice: "1000000",
  slice_peak: "0",
  daily_pnl: "0",
  state: {},
  last_bar_ts: null,
  last_heartbeat_at: null,
  last_error: null,
  created_at: "2026-12-20T09:00:00",
  updated_at: "2026-12-26T09:00:00",
  universe_mode: "auto_turnover",
  universe_status: "ACTIVE",
};

export function ruE2eUniverse(): Record<string, unknown> {
  return ruUniverseFixture(RU_E2E_POLICY) as unknown as Record<string, unknown>;
}

export const RU_E2E_RUN = {
  run_id: "run-e2e-auto",
  owner_id: 1,
  strategy_id: "e2e-auto-strat",
  strategy_name: "E2E 自动跟踪回测",
  param_version: 2,
  universe: ["rb", "hc", "i"],
  interval_minutes: 1,
  status: "SUCCEEDED",
  progress: 100,
  retry_count: 0,
  error: null,
  created_at: "2026-12-01T02:00:00",
  start_date: "2025-11-03",
  end_date: "2025-11-06",
  started_at: "2026-12-01T02:00:00",
  finished_at: "2026-12-01T02:05:00",
  universe_mode: "auto_turnover",
  universe_policy: RU_E2E_POLICY,
  universe_summary: { state: "READY", ready: true, member_union_count: 3, adjustment_count: 2 },
};

export const RU_E2E_REPORT = {
  run_id: RU_E2E_RUN.run_id,
  config: {
    strategy_type: "USER",
    strategy_name: "E2E 自动跟踪回测",
    signal_intervals: ["15m"],
    execution_interval: "1m",
    roll_adjust: "none",
    roll_count: 0,
    universe_policy: RU_E2E_POLICY,
  },
  metrics: {
    total_return_pct: "8.12",
    max_drawdown_pct: "2.35",
    sharpe: "1.42",
    win_rate_pct: "58",
    trade_count: 0,
    roll_count: 0,
  },
  signal_stats: {},
};

export const RU_E2E_TIMELINE = {
  schema_version: 1,
  run_id: RU_E2E_RUN.run_id,
  universe_policy: RU_E2E_POLICY,
  policy_hash: "c".repeat(64),
  range: { start_date: "2025-11-03", end_date: "2025-11-06" },
  timeline_hash: "d".repeat(64),
  summary: {
    policy_hash: "c".repeat(64),
    timeline_hash: "d".repeat(64),
    member_union: ["rb", "hc", "i"],
    member_union_count: 3,
    adjustment_count: 2,
    degraded_days: ["2025-11-06"],
    blocked_windows: [],
    evaluated_days: 3,
    trading_day_count: 4,
    gate: { "100k_units": 2, "50k_units": 1 },
  },
  days: [
    {
      effective_trading_day: "2025-11-03",
      as_of_trading_day: "2025-10-31",
      entry_blocked: false,
      degraded: false,
      reason: null,
      reason_message: null,
      entered: [],
      removed: [],
      exit_only_reasons: {},
      members: [
        {
          symbol: "rb",
          name: "螺纹钢",
          group: "RETAIL",
          group_label: "散户可做",
          avg_turnover_yuan: "4489000000",
          total_turnover_yuan: "89780000000",
          observed_days: 20,
        },
        {
          symbol: "hc",
          name: "热轧卷板",
          group: "RETAIL",
          group_label: "散户可做",
          avg_turnover_yuan: "30000000000",
          total_turnover_yuan: "600000000000",
          observed_days: 20,
        },
      ],
      scores: [],
    },
    {
      effective_trading_day: "2025-11-04",
      as_of_trading_day: "2025-11-03",
      entry_blocked: false,
      degraded: false,
      reason: null,
      reason_message: null,
      entered: ["i"],
      removed: ["hc"],
      exit_only_reasons: { hc: "本次评估未再符合条件" },
      members: [
        {
          symbol: "rb",
          name: "螺纹钢",
          group: "RETAIL",
          group_label: "散户可做",
          avg_turnover_yuan: "4489000000",
          total_turnover_yuan: "89780000000",
          observed_days: 20,
        },
        {
          symbol: "i",
          name: "铁矿石",
          group: "GATE_100K",
          group_label: "10 万门槛",
          avg_turnover_yuan: "123456000000",
          total_turnover_yuan: "2469120000000",
          observed_days: 20,
        },
      ],
      scores: [],
    },
    {
      effective_trading_day: "2025-11-05",
      as_of_trading_day: "2025-11-04",
      entry_blocked: false,
      degraded: false,
      reason: null,
      reason_message: null,
      entered: [],
      removed: ["rb"],
      exit_only_reasons: { rb: "本次评估未再符合条件" },
      members: [
        {
          symbol: "i",
          name: "铁矿石",
          group: "GATE_100K",
          group_label: "10 万门槛",
          avg_turnover_yuan: "123456000000",
          total_turnover_yuan: "2469120000000",
          observed_days: 20,
        },
      ],
      scores: [],
    },
    {
      effective_trading_day: "2025-11-06",
      as_of_trading_day: "2025-11-05",
      entry_blocked: true,
      degraded: true,
      reason: "UNIVERSE_DATA_UNAVAILABLE",
      reason_message: "日线行情不可用",
      entered: [],
      removed: [],
      exit_only_reasons: {},
      members: [
        {
          symbol: "i",
          name: "铁矿石",
          group: "GATE_100K",
          group_label: "10 万门槛",
          avg_turnover_yuan: "123456000000",
          total_turnover_yuan: "2469120000000",
          observed_days: 20,
        },
      ],
      scores: [],
    },
  ],
};

export const RU_E2E_MANUAL_RUN = {
  run_id: "run-e2e-manual",
  owner_id: 1,
  strategy_id: "e2e-manual-strat",
  strategy_name: "E2E 手动回测",
  param_version: 1,
  universe: ["rb", "i"],
  interval_minutes: 15,
  status: "SUCCEEDED",
  progress: 100,
  retry_count: 0,
  error: null,
  created_at: "2026-12-01T01:00:00",
  start_date: "2025-11-03",
  end_date: "2025-11-06",
  started_at: "2026-12-01T01:00:00",
  finished_at: "2026-12-01T01:03:00",
};

export const RU_E2E_LEGACY_RUN = {
  ...RU_E2E_MANUAL_RUN,
  run_id: "run-e2e-legacy",
  strategy_id: "TREND_ATR",
  strategy_name: null,
  universe: [],
};

export const RU_E2E_EMPTY_TIMELINE = {
  schema_version: 1,
  run_id: RU_E2E_RUN.run_id,
  universe_policy: RU_E2E_POLICY,
  policy_hash: "c".repeat(64),
  range: { start_date: "2025-11-03", end_date: "2025-11-06" },
  timeline_hash: "e".repeat(64),
  summary: {
    policy_hash: "c".repeat(64),
    timeline_hash: "e".repeat(64),
    member_union: [],
    member_union_count: 0,
    adjustment_count: 0,
    degraded_days: [],
    blocked_windows: [],
    evaluated_days: 0,
    trading_day_count: 4,
  },
  days: [],
};

/** 评估未生效（全阻断）：保留上一份生效名单与仅平仓，不提供待生效。 */
export function ruE2eBlockedUniverse(): Record<string, unknown> {
  return {
    ...ruE2eUniverse(),
    entry_blocked: true,
    entry_blocked_reason: "UNIVERSE_DATA_UNAVAILABLE",
    pending: null,
    staged: [],
  };
}

/** 合法空名单：有生效名单但零成员，不伪造“已释放”。 */
export function ruE2eEmptyUniverse(): Record<string, unknown> {
  const universe = ruE2eUniverse() as Record<string, unknown> & { current?: Record<string, unknown> };
  return {
    ...universe,
    active: [],
    exit_only: [],
    staged: [],
    pending: null,
    released: [],
    current: {
      ...(universe.current ?? {}),
      applied_active: [],
      applied_exit_only: [],
      exit_only_reasons: {},
      members: [],
    },
  };
}
