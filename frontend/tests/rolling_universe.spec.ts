/** 自动跟踪品种范围纯函数与共享展示组件：
 *  条件换算、用户术语/内部键隔离、参考名单状态与监控只读名单分桶。
 */

import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";
import RollingUniversePreview from "../src/components/RollingUniversePreview.vue";
import RollingUniverseMembers from "../src/components/RollingUniverseMembers.vue";
import {
  DEFAULT_ROLLING_POLICY,
  PREVIEW_COPY,
  ROLLING_EVALUATION_NOTES,
  ROLLING_GROUP_LABELS,
  ROLLING_GROUP_UI_ORDER,
  ROLLING_MODAL_CURRENT_FALLBACK,
  ROLLING_PERMISSION_GATE_NOTE,
  ROLLING_PERMISSION_NOTE,
  ROLLING_PERMISSION_PREFIX,
  ROLLING_SCAN_DISABLED_TEXT,
  ROLLING_FROZEN_NOTE,
  ROLLING_CODE_NOTE,
  ROLLING_EVALUATION_NOTE,
  buildRollingPolicyFromFields,
  defaultRollingUniverseFields,
  formatTurnoverYi,
  formatYiCompact,
  formatYiFixed,
  groupLabel,
  isAutoUniverse,
  isPreviewExpired,
  memberGroupLabel,
  parseYiToYuan,
  policyGroupsText,
  policyIncludesGate,
  policyPermissionNote,
  previewConfirmText,
  previewExpiredTitle,
  previewMemberTurnover,
  previewMembers,
  previewMetaLine,
  previewSummaryText,
  previewTurnoverHeader,
  rollingPlanPreviewText,
  rollingPolicySummary,
  rollingPreviewState,
  staticUniverseSymbols,
} from "../src/lib/rollingUniverse";
import {
  MONITOR_COPY as MONITOR_COPY_LOCAL,
  autoStrategySummaryText,
  blockedReasonText,
  buildInstanceUniverseView,
  instanceEffectiveText,
  instanceRowSummaryText,
  instanceUpdatedText,
  isInstanceUniverseEmpty,
  modalCurrentMembersText,
  pendingTitle,
  policyForVersion,
  releasedLine,
  releasedTimeText,
  type InstanceUniverseResponse,
} from "../src/lib/instanceUniverse";
import { TIMELINE_COPY } from "../src/lib/backtestUniverse";
import { ruUniverseFixture } from "./helpers/rolling_universe_fixtures";

const RU_INTERNAL_TOKENS = [
  "auto_turnover",
  "eligibility_groups",
  "window_trading_days",
  "min_avg_turnover_yuan",
  "exit_only",
  "RETAIL",
  "GATE_100K",
  "GATE_500K",
  "HIGH",
  "MEDIUM",
  "LOW",
  "default40",
  "snapshot",
  "as_of",
  "fallback",
];

const RU_PREVIEW = {
  policy: DEFAULT_ROLLING_POLICY,
  policy_hash: "a".repeat(64),
  as_of_trading_day: "2026-12-25",
  effective_trading_day: "2026-12-28",
  evaluated_at: "2026-12-25T14:02:11",
  source: "computed",
  members: [
    { symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" },
    { symbol: "i", name: "铁矿石", group: "GATE_100K", total_turnover_yuan: "123456000000" },
  ],
  exclusions: [{ symbol: "j", name: "焦炭", reason_code: "INSUFFICIENT_HISTORY", reason_text: "历史交易日不足窗口长度" }],
  counts: { registered: 3, in_selected_groups: 3, evaluated: 2, members: 2, excluded: 1 },
};

const RU_RAW_UNIVERSE: InstanceUniverseResponse = ruUniverseFixture();

describe("自动跟踪条件与金额换算", () => {
  it("默认条件：仅散户可做、20 个交易日、20 亿元，并显式物化全部 policy 字段", () => {
    const built = buildRollingPolicyFromFields(defaultRollingUniverseFields());
    expect(built.errors).toEqual({ eligibilityGroups: null, windowTradingDays: null, minTurnoverYi: null });
    expect(built.policy).toEqual(DEFAULT_ROLLING_POLICY);
    expect(Object.keys(built.policy ?? {}).sort()).toEqual(
      ["effective", "eligibility_groups", "evaluation", "min_avg_turnover_yuan", "mode", "removed_policy", "window_trading_days"].sort(),
    );
    expect(rollingPolicySummary(DEFAULT_ROLLING_POLICY)).toBe("散户可做 · 最近 20 个交易日日均成交额 ≥ 20 亿元");
  });

  it("金额文本按十进制换算为整数元，拒绝零/负数/超两位小数/非法格式/越界", () => {
    expect(parseYiToYuan("20")).toBe(2_000_000_000);
    expect(parseYiToYuan("20.35")).toBe(2_035_000_000);
    expect(parseYiToYuan("0.01")).toBe(1_000_000);
    expect(parseYiToYuan(" 10000000 ")).toBe(1_000_000_000_000_000);
    for (const invalid of ["", "0", "0.00", "-1", "1.234", "abc", "1e3", "10000000.01"]) {
      expect(parseYiToYuan(invalid), invalid).toBeNull();
    }
    expect(formatYiFixed("4489000000")).toBe("44.89");
    expect(formatYiFixed(2_035_000_000)).toBe("20.35");
    expect(formatYiFixed(12345600000000)).toBe("123,456.00");
    expect(formatYiCompact(2_000_000_000)).toBe("20");
    expect(formatYiCompact(2_050_000_000)).toBe("20.5");
    expect(formatTurnoverYi("4489000000")).toBe("44.89 亿元");
    expect(formatTurnoverYi(null)).toBe("金额未记录");
  });

  it("准入分组按后端规范顺序物化；界面选项顺序为 50 万/10 万/散户", () => {
    const built = buildRollingPolicyFromFields({ eligibilityGroups: ["GATE_500K", "GATE_100K"], windowTradingDays: "30", minTurnoverYi: "5.5" });
    expect(built.errors).toEqual({ eligibilityGroups: null, windowTradingDays: null, minTurnoverYi: null });
    expect(built.policy).toMatchObject({ eligibility_groups: ["GATE_100K", "GATE_500K"], window_trading_days: 30, min_avg_turnover_yuan: 550_000_000 });
    expect(ROLLING_GROUP_UI_ORDER.map((group) => ROLLING_GROUP_LABELS[group])).toEqual(["50 万门槛", "10 万门槛", "散户可做"]);
    expect(policyGroupsText(built.policy!)).toBe("10 万门槛、50 万门槛");
    expect(rollingPolicySummary(built.policy!)).toBe("10 万门槛、50 万门槛 · 最近 30 个交易日日均成交额 ≥ 5.5 亿元");
    expect(policyIncludesGate(built.policy)).toBe(true);
    expect(policyIncludesGate({ eligibility_groups: ["RETAIL"] })).toBe(false);
  });

  it("字段错误就近提示：未选分组、窗口非正整数、门槛非正数/格式错误", () => {
    const none = buildRollingPolicyFromFields({ eligibilityGroups: [], windowTradingDays: "20", minTurnoverYi: "20" });
    expect(none.policy).toBeNull();
    expect(none.errors.eligibilityGroups).toBe("请至少选择一个准入分组。");
    for (const windowDays of ["", "0", "-1", "1.5", "abc"]) {
      const res = buildRollingPolicyFromFields({ eligibilityGroups: ["RETAIL"], windowTradingDays: windowDays, minTurnoverYi: "20" });
      expect(res.errors.windowTradingDays, windowDays).toBe("统计窗口需为正整数。");
    }
    for (const threshold of ["", "0", "-3", "1.234", "abc"]) {
      const res = buildRollingPolicyFromFields({ eligibilityGroups: ["RETAIL"], windowTradingDays: "20", minTurnoverYi: threshold });
      expect(res.errors.minTurnoverYi, threshold).toBe("日均成交额门槛需为大于 0 的数字。");
    }
    // 范围上限由后端校验；界面只做正整数/数字格式预检，不在这里改写成其它错误。
    expect(buildRollingPolicyFromFields({ eligibilityGroups: ["RETAIL"], windowTradingDays: "300", minTurnoverYi: "20" }).errors.windowTradingDays).toBeNull();
  });

  it("权限提示：纯散户组只说不校验权限；含门槛组追加确认账号可交易", () => {
    const retail = { eligibility_groups: ["RETAIL"] as const };
    expect(policyPermissionNote({ eligibility_groups: [...retail.eligibility_groups] })).toBe(ROLLING_PERMISSION_PREFIX);
    const gate = policyPermissionNote({ eligibility_groups: ["RETAIL", "GATE_100K"] });
    expect(gate).toBe(ROLLING_PERMISSION_PREFIX + ROLLING_PERMISSION_GATE_NOTE);
    expect(gate).toBe(ROLLING_PERMISSION_NOTE);
  });

  it("计划预览句：自动跟踪显式带条件摘要；未完善条件时提示先填条件", () => {
    expect(rollingPlanPreviewText(DEFAULT_ROLLING_POLICY, { evaluation: "15m / 60m", execution: "1m", ruleCount: 1 })).toBe(
      "执行计划 · 自动跟踪 · 准入分组 散户可做 · 最近 20 个交易日日均成交额 ≥ 20 亿元 · 评估 15m / 60m → 执行 1m · 规则 1 条",
    );
    expect(rollingPlanPreviewText(null, { evaluation: "15m", execution: "1m", ruleCount: 1 })).toContain("请先完善跟踪条件");
  });

  it("分组展示不直出内部枚举，未知/缺失显式说明", () => {
    expect(groupLabel("RETAIL")).toBe("散户可做");
    expect(groupLabel("GATE_100K")).toBe("10 万门槛");
    expect(groupLabel("GATE_500K")).toBe("50 万门槛");
    expect(memberGroupLabel("GATE_100K")).toBe("10 万门槛");
    expect(memberGroupLabel(null, "GATE_100K")).toBe("准入分组未记录");
    expect(memberGroupLabel(null, "10 万门槛")).toBe("10 万门槛");
    expect(memberGroupLabel("SOMETHING_ELSE")).toBe("准入分组未记录");
  });

  it("universe 形态互斥：自动策略不当作静态 symbols；静态解析不受影响", () => {
    expect(isAutoUniverse(DEFAULT_ROLLING_POLICY)).toBe(true);
    expect(isAutoUniverse({ mode: "symbols", symbols: ["rb"] })).toBe(false);
    expect(staticUniverseSymbols(DEFAULT_ROLLING_POLICY)).toEqual([]);
    expect(staticUniverseSymbols({ mode: "symbols", symbols: ["rb", "i"] })).toEqual(["rb", "i"]);
    expect(policyForVersion({ plan: { universe: DEFAULT_ROLLING_POLICY } })).toEqual(DEFAULT_ROLLING_POLICY);
    expect(policyForVersion({ plan: { universe: { mode: "symbols", symbols: ["rb"] } } })).toBeNull();
  });
});

describe("参考名单预览状态与文案", () => {
  it("就绪：摘要按成员数/窗口拼装，表格金额按亿元两位小数；无成交额时按总额与窗口换算", () => {
    expect(previewMembers(RU_PREVIEW)).toHaveLength(2);
    expect(previewSummaryText(RU_PREVIEW)).toBe("共 2 个品种符合条件，按最近 20 个交易日日均成交额从高到低排列。");
    expect(previewTurnoverHeader(20)).toBe("最近 20 个交易日日均成交额（亿元）");
    expect(previewMemberTurnover(RU_PREVIEW, RU_PREVIEW.members[0])).toBe("44.89");
    expect(previewMemberTurnover(RU_PREVIEW, RU_PREVIEW.members[1])).toBe("61.73");
    expect(previewMetaLine(RU_PREVIEW)).toBe("数据截至 2026-12-25 收盘 · 更新于 14:02:11");
    expect(previewConfirmText(RU_PREVIEW, { loading: false, error: null, dirty: false })).toBe("2 个（截至 2026-12-25，仅供参考，以生效名单为准）");
  });

  it("配额截取：摘要说明合格总数与配额上限，不把截取后的名单说成全部合格", () => {
    const capped = { ...RU_PREVIEW, members: RU_PREVIEW.members.slice(0, 1), member_limit: 1, qualified_member_count: 2 };
    expect(previewSummaryText(capped)).toBe("共 2 个品种符合条件；受单实例订阅品种数配额上限 1 个限制，按最近 20 个交易日日均成交额从高到低保留前 1 个。");
  });

  it("确认页摘要：加载/失败/条件已修改时明说暂未取得，不把旧预览当最新", () => {
    expect(previewConfirmText(null, { loading: true, error: null, dirty: false })).toBe("暂未取得参考名单，不影响创建");
    expect(previewConfirmText(RU_PREVIEW, { loading: false, error: { kind: "unavailable" }, dirty: false })).toBe("暂未取得参考名单，不影响创建");
    expect(previewConfirmText(RU_PREVIEW, { loading: false, error: null, dirty: true })).toBe("暂未取得参考名单，不影响创建");
    expect(previewConfirmText(RU_PREVIEW, { loading: true, error: null, dirty: false })).toBe("暂未取得参考名单，不影响创建");
    expect(previewConfirmText({ ...RU_PREVIEW, members: [] }, { loading: false, error: null, dirty: false })).toBe(
      "0 个（截至 2026-12-25，仅供参考，以生效名单为准）",
    );
  });

  it("状态映射：首次加载/刷新旧结果/就绪/合法空/条件已修改/过期/错误/未生成", () => {
    const base = { preview: RU_PREVIEW, loading: false, error: null, dirty: false, expired: false };
    expect(rollingPreviewState({ ...base, preview: null })).toBe("idle");
    expect(rollingPreviewState({ ...base, preview: null, loading: true })).toBe("loading");
    expect(rollingPreviewState({ ...base, loading: true })).toBe("refreshing");
    expect(rollingPreviewState(base)).toBe("ready");
    expect(rollingPreviewState({ ...base, preview: { ...RU_PREVIEW, members: [] } })).toBe("empty");
    expect(rollingPreviewState({ ...base, dirty: true })).toBe("dirty");
    expect(rollingPreviewState({ ...base, expired: true })).toBe("expired");
    expect(rollingPreviewState({ ...base, error: { kind: "unavailable" }, preview: null })).toBe("error");
    expect(rollingPreviewState({ ...base, error: { kind: "unavailable" } })).toBe("error_stale");
    expect(rollingPreviewState({ ...base, error: { kind: "not_ready" }, preview: null })).toBe("not_ready");
    expect(rollingPreviewState({ ...base, error: { kind: "not_ready" }, dirty: true })).toBe("dirty");
  });

  it("过期判定：后端显式标记、最新 finalized 日更新、页面跨日；同日正常数据不算过期", () => {
    expect(isPreviewExpired(RU_PREVIEW, "2026-12-25", "2026-12-25")).toBe(false);
    expect(isPreviewExpired({ ...RU_PREVIEW, stale: true }, "2026-12-25", "2026-12-25")).toBe(true);
    expect(isPreviewExpired({ ...RU_PREVIEW, latest_finalized_day: "2026-12-26" }, "2026-12-25", "2026-12-25")).toBe(true);
    expect(isPreviewExpired(RU_PREVIEW, "2026-12-25", "2026-12-26")).toBe(true);
    expect(isPreviewExpired(null, "2026-12-25", "2026-12-26")).toBe(false);
    expect(previewExpiredTitle(RU_PREVIEW)).toBe("参考名单已过期（数据截至 2026-12-25）。");
    expect(previewExpiredTitle({ ...RU_PREVIEW, as_of_trading_day: null })).toBe("参考名单已过期。");
  });

  it("所有用户可见文案不出现内部键/枚举（自动跟踪术语隔离）", () => {
    const visible = [
      ...Object.values(PREVIEW_COPY),
      ...Object.values(MONITOR_COPY_LOCAL),
      ...Object.values(TIMELINE_COPY),
      ...Object.values(ROLLING_GROUP_LABELS),
      ...ROLLING_EVALUATION_NOTES,
      ROLLING_EVALUATION_NOTE,
      ROLLING_PERMISSION_NOTE,
      ROLLING_PERMISSION_PREFIX,
      ROLLING_PERMISSION_GATE_NOTE,
      ROLLING_SCAN_DISABLED_TEXT,
      ROLLING_FROZEN_NOTE,
      ROLLING_CODE_NOTE,
      rollingPolicySummary(DEFAULT_ROLLING_POLICY),
      rollingPolicySummary({ ...DEFAULT_ROLLING_POLICY, eligibility_groups: ["RETAIL", "GATE_100K", "GATE_500K"] }),
      previewSummaryText(RU_PREVIEW),
      previewExpiredTitle(RU_PREVIEW),
      previewConfirmText(RU_PREVIEW, { loading: false, error: null, dirty: false }),
    ].join("\n");
    for (const token of RU_INTERNAL_TOKENS) {
      expect(visible, token).not.toContain(token);
    }
    expect(visible).not.toMatch(/(^|\s)-(\s|$)/);
  });
});

describe("参考名单卡渲染（共享组件）", () => {
  it("首次加载：显示三行骨架与“正在计算参考名单…”，不显示 0 个品种冒充空名单", () => {
    const wrapper = mount(RollingUniversePreview, {
      props: { preview: null, loading: true, error: null, dirty: false, expired: false },
    });
    expect(wrapper.attributes("aria-busy")).toBe("true");
    expect(wrapper.get('[data-testid="rolling-preview-loading"]').text()).toContain("正在计算参考名单…");
    expect(wrapper.findAll(".ru-skeleton-line")).toHaveLength(3);
    expect(wrapper.find('[data-testid="rolling-preview-table"]').exists()).toBe(false);
    expect(wrapper.text()).not.toContain("0 个");
    expect(wrapper.find('[data-testid="rolling-preview-refresh"]').attributes("disabled")).toBeDefined();
  });

  it("就绪：展示试算标签、数据时间、摘要、成员金额与分组；可折叠数据不足项", async () => {
    const wrapper = mount(RollingUniversePreview, {
      props: { preview: RU_PREVIEW, loading: false, error: null, dirty: false, expired: false },
    });
    expect(wrapper.text()).toContain("按当前条件试算");
    expect(wrapper.get('[data-testid="rolling-preview-meta"]').text()).toBe("数据截至 2026-12-25 收盘 · 更新于 14:02:11");
    expect(wrapper.get('[data-testid="rolling-preview-summary"]').text()).toBe("共 2 个品种符合条件，按最近 20 个交易日日均成交额从高到低排列。");
    const rbRow = wrapper.get('[data-testid="rolling-preview-member-rb"]');
    expect(rbRow.text()).toContain("rb");
    expect(rbRow.text()).toContain("螺纹钢");
    expect(rbRow.text()).toContain("散户可做");
    expect(rbRow.text()).toContain("44.89");
    expect(wrapper.get('[data-testid="rolling-preview-member-i"]').text()).toContain("10 万门槛");
    expect(wrapper.get('[data-testid="rolling-preview-member-i"]').text()).toContain("61.73");
    const toggle = wrapper.get('[data-testid="rolling-preview-exclusions-toggle"]');
    expect(toggle.text()).toContain("因数据不足未纳入（1）");
    expect(wrapper.find('[data-testid="rolling-preview-exclusions"]').exists()).toBe(false);
    await toggle.trigger("click");
    expect(wrapper.get('[data-testid="rolling-preview-exclusion-j"]').text()).toContain("j");
    expect(wrapper.get('[data-testid="rolling-preview-exclusion-j"]').text()).toContain("数据不足");
  });

  it("合法空态：明确说明仍可创建且名单为空时不会新开仓", () => {
    const wrapper = mount(RollingUniversePreview, {
      props: {
        preview: { ...RU_PREVIEW, members: [], exclusions: [], counts: { evaluated: 2, members: 0 } },
        loading: false,
        error: null,
        dirty: false,
        expired: false,
      },
    });
    expect(wrapper.get('[data-testid="rolling-preview-empty"]').text()).toContain("当前条件下没有符合条件的品种。");
    expect(wrapper.text()).toContain("仍可创建自动跟踪策略；名单为空时不会新开仓。");
    expect(wrapper.find('[data-testid="rolling-preview-table"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="rolling-preview-summary"]').exists()).toBe(false);
    expect(wrapper.text()).not.toContain("共 0 个品种符合条件");
  });

  it("尚未生成：说明创建后首次评估成功才生成，并可点更新参考名单", async () => {
    const wrapper = mount(RollingUniversePreview, {
      props: { preview: null, loading: false, error: { kind: "not_ready" }, dirty: false, expired: false },
    });
    expect(wrapper.get('[data-testid="rolling-preview-not-ready"]').text()).toContain("参考名单尚未生成。");
    expect(wrapper.text()).toContain("创建后将在首次评估成功时生成名单，并自下一交易日起生效；此前不会新开仓。");
    await wrapper.get('[data-testid="rolling-preview-refresh"]').trigger("click");
    expect(wrapper.emitted("refresh")).toHaveLength(1);
  });

  it("加载失败：卡片内错误与重试；有旧结果时标“上次成功结果，可能已过期”而不冒充当最新", async () => {
    const failed = mount(RollingUniversePreview, {
      props: { preview: null, loading: false, error: { kind: "unavailable" }, dirty: false, expired: false },
    });
    expect(failed.get('[data-testid="rolling-preview-error"]').text()).toContain("参考名单加载失败，暂时无法预览。");
    expect(failed.text()).toContain("可重试；仍可继续创建，创建后由系统自动评估。");
    await failed.get('[data-testid="rolling-preview-retry"]').trigger("click");
    expect(failed.emitted("refresh")).toHaveLength(1);

    const stale = mount(RollingUniversePreview, {
      props: { preview: RU_PREVIEW, loading: false, error: { kind: "unavailable" }, dirty: false, expired: false },
    });
    expect(stale.find('[data-testid="rolling-preview-error"]').exists()).toBe(true);
    expect(stale.get('[data-testid="rolling-preview-stale-label"]').text()).toBe("上次成功结果，可能已过期。");
    expect(stale.get('[data-testid="rolling-preview-table"]').text()).toContain("rb");
    expect(stale.find('[data-testid="rolling-preview-summary"]').exists()).toBe(false);
  });

  it("条件已修改/过期：保留旧表并标注，刷新按钮触发父级重取", async () => {
    const dirty = mount(RollingUniversePreview, {
      props: { preview: RU_PREVIEW, loading: false, error: null, dirty: true, expired: false },
    });
    expect(dirty.get('[data-testid="rolling-preview-dirty"]').text()).toBe("条件已修改，以下为修改前的参考名单。");
    expect(dirty.get('[data-testid="rolling-preview-table"]').text()).toContain("rb");
    await dirty.get('[data-testid="rolling-preview-refresh"]').trigger("click");
    expect(dirty.emitted("refresh")).toHaveLength(1);

    const expired = mount(RollingUniversePreview, {
      props: { preview: RU_PREVIEW, loading: false, error: null, dirty: false, expired: true },
    });
    expect(expired.get('[data-testid="rolling-preview-expired"]').text()).toBe(
      "参考名单已过期（数据截至 2026-12-25）。以下名单可能已变化，以生效后的名单为准。",
    );
    expect(expired.get('[data-testid="rolling-preview-table"]').text()).toContain("rb");
  });
});

describe("实例跟踪名单分桶与监控摘要", () => {
  it("当前生效/仅平仓/待生效/已移出按接口分桶；已回当前名单的 released 条目不重复显示", () => {
    const view = buildInstanceUniverseView({
      ...RU_RAW_UNIVERSE,
      released: [...RU_RAW_UNIVERSE.released, { symbol: "rb", released_at: "2026-12-28T10:00:00" }],
    });
    expect(view.hasCurrent).toBe(true);
    expect(view.blocked).toBe(false);
    expect(view.active.map((item) => item.symbol)).toEqual(["rb", "i"]);
    expect(view.active[0]).toMatchObject({ symbol: "rb", name: "螺纹钢", groupLabel: "散户可做", avgTurnoverYi: "44.89" });
    expect(view.active[1]).toMatchObject({ symbol: "i", groupLabel: "10 万门槛", avgTurnoverYi: "1,234.56" });
    expect(view.exitOnly).toHaveLength(1);
    expect(view.exitOnly[0]).toMatchObject({ symbol: "j", name: "焦炭", groupLabel: "10 万门槛", reasonText: "本次评估未再符合条件。" });
    expect(view.pending).toMatchObject({ effectiveDay: "2026-12-30", asOfDay: "2026-12-26", entered: ["hc"], removed: ["j"] });
    expect(view.released.map((item) => item.symbol)).toEqual(["ap"]);
    expect(view.released[0]).toMatchObject({ symbol: "ap", releasedAt: "2026-12-30T14:52:00" });
    expect(releasedLine(view.released[0])).toBe("已移出 · 订阅已释放（2026-12-30 14:52）");
    expect(releasedTimeText(null)).toBe("时间未知");
    expect(instanceEffectiveText(view)).toBe("自 2026-12-29 起生效 · 数据截至 2026-12-25 收盘");
    expect(instanceUpdatedText(view)).toBe("更新于 14:02:11");
    expect(instanceRowSummaryText(view)).toBe("自动跟踪 · 当前 2 个品种");
    expect(pendingTitle("2026-12-30")).toBe("下一交易日生效（2026-12-30）");
    expect(pendingTitle(null)).toBe("下一交易日生效");
  });

  it("仅平仓原因优先取 current.exit_only_reasons；数据类原因用专项说明，缺失回退默认", () => {
    const raw = {
      ...RU_RAW_UNIVERSE,
      current: { ...RU_RAW_UNIVERSE.current!, exit_only_reasons: { j: "INSUFFICIENT_HISTORY" } },
      pending: { ...RU_RAW_UNIVERSE.pending!, exit_only_reasons: { j: "UNIVERSE_REMOVED" } },
    };
    const view = buildInstanceUniverseView(raw);
    expect(view.exitOnly[0].reasonText).toBe("行情数据不足，本次移出。");
    // current 缺原因时可回退 pending；两者都缺回退默认说明，不显示内部码。
    const fallbackPending = buildInstanceUniverseView({
      ...raw,
      current: { ...RU_RAW_UNIVERSE.current!, exit_only_reasons: {} },
      pending: { ...RU_RAW_UNIVERSE.pending!, exit_only_reasons: { j: "NO_DAY_DATA" } },
    });
    expect(fallbackPending.exitOnly[0].reasonText).toBe("行情数据不足，本次移出。");
    const noReasons = buildInstanceUniverseView({
      ...raw,
      current: { ...RU_RAW_UNIVERSE.current!, exit_only_reasons: {} },
      pending: { ...RU_RAW_UNIVERSE.pending!, exit_only_reasons: null },
    });
    expect(noReasons.exitOnly[0].reasonText).toBe("本次评估未再符合条件。");
    expect(noReasons.exitOnly[0].reasonText).not.toContain("UNIVERSE_REMOVED");
  });

  it("列表为空不推导已释放；只有 released[] 才是订阅释放确认", () => {
    const raw: InstanceUniverseResponse = {
      ...RU_RAW_UNIVERSE,
      active: [],
      exit_only: [],
      staged: [],
      pending: null,
      released: [],
      subscriptions: [
        { symbol: "rb", interval: "15m" },
        { symbol: "i", interval: "15m" },
      ],
      current: {
        effective_trading_day: "2026-12-29",
        as_of_trading_day: "2026-12-25",
        applied_at: "2026-12-26T14:02:11",
        members: [],
        applied_active: [],
        applied_exit_only: [],
      },
    };
    const view = buildInstanceUniverseView(raw);
    expect(view.released).toEqual([]);
    expect(view.exitOnly).toEqual([]);
    expect(view.pending).toBeNull();
    expect(isInstanceUniverseEmpty(view, raw)).toBe(true);
    expect(instanceRowSummaryText(view)).toBe("自动跟踪 · 当前 0 个品种");
  });

  it("评估未生效：隐藏待生效块、保留当前生效与仅平仓，并给可读原因", () => {
    const raw: InstanceUniverseResponse = { ...RU_RAW_UNIVERSE, entry_blocked: true, entry_blocked_reason: "UNIVERSE_BLOCKED" };
    const view = buildInstanceUniverseView(raw);
    expect(view.blocked).toBe(true);
    expect(view.blockedReasonText).toBe("名单评估未生效");
    expect(view.pending).toBeNull();
    expect(view.active.map((item) => item.symbol)).toEqual(["rb", "i"]);
    expect(view.exitOnly.map((item) => item.symbol)).toEqual(["j"]);
    expect(view.pendingEffectiveDay).toBeNull();
    expect(instanceRowSummaryText(view)).toBe("自动跟踪 · 当前 2 个品种 · 评估未生效");
    expect(blockedReasonText("UNIVERSE_SNAPSHOT_MISSING", false)).toBe("尚无生效名单");
    expect(blockedReasonText("UNIVERSE_DATA_UNAVAILABLE", true)).toBe("行情数据不可用");
    expect(blockedReasonText(null, true)).toBe("名单评估未生效");
  });

  it("未初始化/无当前名单：只显示尚无生效名单的阻断口径，不显示待生效", () => {
    const raw: InstanceUniverseResponse = {
      ...RU_RAW_UNIVERSE,
      active: [],
      exit_only: [],
      staged: [],
      pending: null,
      released: [],
      entry_blocked: true,
      entry_blocked_reason: "UNIVERSE_SNAPSHOT_MISSING",
      current: null,
    };
    const view = buildInstanceUniverseView(raw);
    expect(view.hasCurrent).toBe(false);
    expect(view.pending).toBeNull();
    expect(view.blockedReasonText).toBe("尚无生效名单");
    expect(MONITOR_COPY_LOCAL.blockedNoCurrent).toContain("尚无生效名单，已暂停新开仓");
  });

  it("策略头部/弹窗摘要：有实例名单状态用当前生效数，取不到用评估说明与启动说明", () => {
    const view = buildInstanceUniverseView(RU_RAW_UNIVERSE);
    expect(autoStrategySummaryText([view], true)).toBe("自动跟踪 · 当前生效 2 个品种");
    expect(autoStrategySummaryText([], false)).toBe("自动跟踪 · 每日收盘后评估");
    expect(autoStrategySummaryText([null], true)).toBe("自动跟踪 · 每日收盘后评估");
    const instances = [
      { instance_id: "inst-manual", universe_mode: "symbols" },
      { instance_id: "inst-auto", universe_mode: "auto_turnover" },
    ];
    expect(modalCurrentMembersText(instances, { "inst-auto": view }, DEFAULT_ROLLING_POLICY)).toBe("当前生效名单：2 个品种（自 2026-12-29 起生效）");
    expect(modalCurrentMembersText(instances, { "inst-auto": view }, { ...DEFAULT_ROLLING_POLICY, window_trading_days: 30 })).toBe(
      ROLLING_MODAL_CURRENT_FALLBACK,
    );
    expect(modalCurrentMembersText([], {}, DEFAULT_ROLLING_POLICY)).toBe(ROLLING_MODAL_CURRENT_FALLBACK);
    expect(ROLLING_MODAL_CURRENT_FALLBACK).toBe("启动后按生效名单订阅；尚无生效名单时不会开仓。");
  });
});

describe("实例监控「跟踪名单」卡渲染（共享组件）", () => {
  const RU_READY_PROPS = { universe: RU_RAW_UNIVERSE, loading: false, error: null, fallbackPolicy: DEFAULT_ROLLING_POLICY };

  it("首次加载：卡内区域 loading，不发散为空态", () => {
    const wrapper = mount(RollingUniverseMembers, { props: { universe: null, loading: true, error: null } });
    expect(wrapper.get('[data-testid="instance-universe-loading"]').text()).toContain("正在加载跟踪名单…");
    expect(wrapper.find('[data-testid="instance-universe-empty"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="instance-universe-released"]').exists()).toBe(false);
  });

  it("加载失败无数据：明确无法确认当前名单并可重试", async () => {
    const wrapper = mount(RollingUniverseMembers, { props: { universe: null, loading: false, error: "API failed" } });
    expect(wrapper.get('[data-testid="instance-universe-error"]').text()).toContain("跟踪名单加载失败，暂时无法确认当前名单。");
    await wrapper.get('[data-testid="instance-universe-retry"]').trigger("click");
    expect(wrapper.emitted("refresh")).toHaveLength(1);
    expect(wrapper.text()).not.toContain("API failed");
  });

  it("就绪：展示生效信息/新鲜度/当前计数、当前生效成员与仅平仓成员及原因", () => {
    const wrapper = mount(RollingUniverseMembers, { props: RU_READY_PROPS });
    expect(wrapper.get('[data-testid="instance-universe-current-tag"]').text()).toBe("当前生效名单");
    expect(wrapper.get('[data-testid="instance-universe-effective"]').text()).toBe("自 2026-12-29 起生效 · 数据截至 2026-12-25 收盘");
    expect(wrapper.get('[data-testid="instance-universe-updated"]').text()).toBe("更新于 14:02:11");
    expect(wrapper.get('[data-testid="instance-universe-count"]').text()).toBe("当前 2 个品种");
    const rb = wrapper.get('[data-testid="instance-universe-active-rb"]');
    expect(rb.text()).toContain("rb");
    expect(rb.text()).toContain("螺纹钢");
    expect(rb.text()).toContain("散户可做");
    expect(rb.text()).toContain("44.89");
    expect(rb.text()).toContain("生效中");
    expect(wrapper.get('[data-testid="instance-universe-active-table"]').text()).toContain("最近 20 个交易日日均成交额（亿元）");
    const exit = wrapper.get('[data-testid="instance-universe-exit-only"]');
    expect(exit.text()).toContain("仅平仓");
    expect(exit.text()).toContain("退出中");
    expect(exit.text()).not.toContain("仅平仓（退出中）");
    expect(exit.text()).toContain("不再新开仓");
    expect(exit.text()).toContain("退出中：等待持仓退出与未完成订单结束。");
    expect(exit.text()).toContain("焦炭");
    expect(wrapper.get('[data-testid="instance-universe-exit-reason-j"]').text()).toContain("本次评估未再符合条件。");
  });

  it("待生效：下一交易日生效日期、新纳入/移出文案与“移出后仅平仓”限定", () => {
    const wrapper = mount(RollingUniverseMembers, { props: RU_READY_PROPS });
    const pending = wrapper.get('[data-testid="instance-universe-pending"]');
    expect(pending.text()).toContain("下一交易日生效（2026-12-30）");
    expect(pending.get('[data-testid="instance-universe-pending-entered"]').text()).toContain("新纳入 1 个：hc");
    expect(pending.get('[data-testid="instance-universe-pending-removed"]').text()).toBe("移出 1 个：j（移出后仅平仓）");
    expect(pending.text()).toContain("以下调整将在下一交易日生效；生效前仍按当前名单执行。");
  });

  it("已移出默认折叠；展开显示订阅已释放时间，不把当前成员混入", async () => {
    const wrapper = mount(RollingUniverseMembers, { props: RU_READY_PROPS });
    const toggle = wrapper.get('[data-testid="instance-universe-released-toggle"]');
    expect(toggle.text()).toContain("已移出（1）");
    expect(wrapper.find('[data-testid="instance-universe-released-list"]').exists()).toBe(false);
    await toggle.trigger("click");
    const list = wrapper.get('[data-testid="instance-universe-released-list"]');
    expect(list.get('[data-testid="instance-universe-released-ap"]').text()).toBe("ap · 已移出 · 订阅已释放（2026-12-30 14:52）");
    expect(list.text()).not.toContain("rb");
  });

  it("评估未生效：提示保留旧名单并暂停全部新开仓，不展示待生效", () => {
    const wrapper = mount(RollingUniverseMembers, {
      props: { ...RU_READY_PROPS, universe: { ...RU_RAW_UNIVERSE, entry_blocked: true, entry_blocked_reason: "UNIVERSE_BLOCKED" } },
    });
    const blocked = wrapper.get('[data-testid="instance-universe-blocked"]');
    expect(blocked.text()).toContain("本次名单评估未生效，已暂停该实例的全部新开仓。");
    expect(blocked.text()).toContain("仍按 2026-12-25 评估的名单运行（自 2026-12-29 起生效）。");
    expect(blocked.text()).toContain("恢复前不新开仓，已有持仓可按策略退出。");
    expect(wrapper.find('[data-testid="instance-universe-pending"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="instance-universe-active-rb"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="instance-universe-exit-only-j"]').exists()).toBe(true);
  });

  it("空名单合法空态：不显示为已释放，也不把列表为空推导成释放", () => {
    const raw: InstanceUniverseResponse = {
      ...RU_RAW_UNIVERSE,
      active: [],
      exit_only: [],
      staged: [],
      pending: null,
      released: [],
      current: {
        effective_trading_day: "2026-12-29",
        as_of_trading_day: "2026-12-25",
        applied_at: "2026-12-26T14:02:11",
        members: [],
        applied_active: [],
        applied_exit_only: [],
      },
    };
    const wrapper = mount(RollingUniverseMembers, { props: { ...RU_READY_PROPS, universe: raw } });
    expect(wrapper.get('[data-testid="instance-universe-empty"]').text()).toContain("当前没有符合条件的品种。");
    expect(wrapper.text()).toContain("该实例不会新开仓；已有持仓继续按策略退出。");
    expect(wrapper.find('[data-testid="instance-universe-released"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="instance-universe-exit-only"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="instance-universe-count"]').text()).toBe("当前 0 个品种");
  });

  it("有旧数据时刷新失败：保留旧数据并标注可能已过期，提供重试", async () => {
    const wrapper = mount(RollingUniverseMembers, { props: { ...RU_READY_PROPS, error: "network" } });
    const alert = wrapper.get('[data-testid="instance-universe-stale-error"]');
    expect(alert.text()).toContain("跟踪名单加载失败，暂时无法确认当前名单。 上次成功数据可能已过期。");
    expect(wrapper.get('[data-testid="instance-universe-active-rb"]').text()).toContain("rb");
    await wrapper.get('[data-testid="instance-universe-retry"]').trigger("click");
    expect(wrapper.emitted("refresh")).toHaveLength(1);
  });
});
