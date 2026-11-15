/** 回测/扫描品种分组（B7 / R-20 / R-21）：三组展示、散户评级、默认勾选、旧响应兼容。
 *
 *  契约要点：
 *  - 组顺序「50 万门槛 / 10 万门槛 / 散户可做 / 数据不足」，NO_GATE 不得出现在任何文本；
 *  - 仅散户组有评级、仅散户组进默认集合；门槛组不默认；
 *  - `liquidity_meta.default_symbols` 为权威；stale 时默认空并给提示；
 *  - 旧响应（只有 liquidity_tier）按旧六档展示，默认仍为高 + 中流动性。
 */

import { describe, expect, it } from "vitest";
import type { InstrumentItem, LiquidityMeta } from "../src/api/market";
import {
  GROUP_KEY_PREFIX,
  LEGACY_GROUP_KEY_PREFIX,
  SYMBOL_KEY_PREFIX,
  buildInstrumentTree,
  buildLiquidityNotice,
  defaultLiquiditySymbols,
  formatRetailScore,
  groupInstrumentsByLiquidity,
  normalizeLiquidityGroup,
  retailReasonText,
  symbolsFromTreeKeys,
  treeKeysFromSymbols,
} from "../src/lib/instrumentGroups";

function instrument(
  symbol: string,
  overrides: Partial<InstrumentItem> = {},
): InstrumentItem {
  return {
    symbol,
    name: `${symbol}名`,
    exchange: "SHFE",
    multiplier: "10",
    tick_size: "1",
    last_close: 1,
    prev_close: 1,
    change_pct: 0,
    has_minute: true,
    ...overrides,
  };
}

function retail(
  symbol: string,
  grade: InstrumentItem["retail_grade"],
  rank: number | null,
  extra: Partial<InstrumentItem> = {},
): InstrumentItem {
  return instrument(symbol, {
    liquidity_group: "RETAIL",
    retail_grade: grade,
    retail_rank: rank,
    default_selected: grade === "HIGH" || grade === "MEDIUM",
    retail_score: rank === null ? null : 12345678900 - rank * 1000,
    retail_reason:
      grade === "HIGH" ? "TOP20" : grade === "MEDIUM" ? "RANK_21_40" : grade === "LOW" ? "RANK_BEYOND_40" : "NO_SCORE",
    ...extra,
  });
}

const NEW_ITEMS: InstrumentItem[] = [
  instrument("IF", { liquidity_group: "GATE_500K", default_selected: false, retail_reason: "NOT_ELIGIBLE" }),
  instrument("I", { liquidity_group: "GATE_100K", default_selected: false, retail_reason: "NOT_ELIGIBLE" }),
  retail("rb", "HIGH", 1),
  retail("cu", "HIGH", 2),
  retail("ag", "MEDIUM", 21),
  retail("jd", "LOW", 41),
  retail("xx", "UNKNOWN", null),
  instrument("zz", { liquidity_group: "UNKNOWN", retail_reason: "NO_MAPPING" }),
];

const NEW_META: LiquidityMeta = {
  as_of: "2026-11-14",
  stale: false,
  default_symbols: ["rb", "cu", "ag"],
};

describe("适当性三组（新响应）", () => {
  it("固定顺序、空组不返回、UNKNOWN 单列", () => {
    const groups = groupInstrumentsByLiquidity(NEW_ITEMS, NEW_META);
    expect(groups.map((group) => group.group)).toEqual([
      "GATE_500K",
      "GATE_100K",
      "RETAIL",
      "UNKNOWN",
    ]);
    expect(groups.map((group) => group.label)).toEqual([
      "50 万门槛",
      "10 万门槛",
      "散户可做",
      "数据不足",
    ]);
    expect(groups[0].symbols).toEqual(["IF"]);
    expect(groups[2].symbols).toEqual(["rb", "cu", "ag", "jd", "xx"]);
    expect(groups[3].symbols).toEqual(["zz"]);
  });

  it("NO_GATE 归一为 RETAIL，树中不出现内部值", () => {
    expect(normalizeLiquidityGroup("NO_GATE")).toBe("RETAIL");
    expect(normalizeLiquidityGroup("no_gate")).toBe("RETAIL");
    const items = [instrument("rb", { liquidity_group: "RETAIL", retail_grade: "HIGH", retail_rank: 3 })];
    const tree = buildInstrumentTree(items);
    expect(tree[0].key).toBe(`${GROUP_KEY_PREFIX}RETAIL`);
    expect(JSON.stringify(tree)).not.toContain("NO_GATE");
  });

  it("缺失分组字段的品种归数据不足，不默认为散户", () => {
    const items = [instrument("rb", { liquidity_group: "GATE_500K" }), instrument("xx")];
    const groups = groupInstrumentsByLiquidity(items);
    expect(groups.find((group) => group.group === "UNKNOWN")?.symbols).toEqual(["xx"]);
    expect(defaultLiquiditySymbols(items)).toEqual([]);
  });

  it("树：分组 key 带前缀，散户组叶子带评级与中文原因", () => {
    const tree = buildInstrumentTree(NEW_ITEMS, NEW_META);
    expect(tree[0].key).toBe(`${GROUP_KEY_PREFIX}GATE_500K`);
    expect(tree[0].label).toBe("50 万门槛（1）");
    expect(tree[0].children?.[0]).toMatchObject({
      key: `${SYMBOL_KEY_PREFIX}IF`,
      label: "IF · IF名",
      hint: "不参与默认排名",
    });
    const retailGroup = tree.find((node) => node.key === `${GROUP_KEY_PREFIX}RETAIL`);
    expect(retailGroup?.label).toBe("散户可做（5）");
    expect(retailGroup?.children?.[0]).toMatchObject({
      key: `${SYMBOL_KEY_PREFIX}rb`,
      label: "rb · rb名",
      grade: "HIGH",
      gradeLabel: "高",
    });
    expect(retailGroup?.children?.[0].hint).toBe("散户组第 1 名 · 评分 123.46 亿");
    const low = retailGroup?.children?.find((node) => node.key === `${SYMBOL_KEY_PREFIX}jd`);
    expect(low).toMatchObject({ grade: "LOW", gradeLabel: "低" });
    const noScore = retailGroup?.children?.find((node) => node.key === `${SYMBOL_KEY_PREFIX}xx`);
    expect(noScore).toMatchObject({ grade: "UNKNOWN" });
    expect(noScore?.hint).toBe("评分数据缺失");
    const unknownGroup = tree.find((node) => node.key === `${GROUP_KEY_PREFIX}UNKNOWN`);
    expect(unknownGroup?.children?.[0].hint).toContain("未纳入适当性分组映射");
  });

  it("默认勾选以 liquidity_meta.default_symbols 为准，且只含存在的品种", () => {
    expect(defaultLiquiditySymbols(NEW_ITEMS, NEW_META)).toEqual(["rb", "cu", "ag"]);
    expect(
      defaultLiquiditySymbols(NEW_ITEMS, { default_symbols: ["rb", "not-exist"] }),
    ).toEqual(["rb"]);
  });

  it("无 meta 时用逐条 default_selected；门槛组永不默认", () => {
    expect(defaultLiquiditySymbols(NEW_ITEMS)).toEqual(["rb", "cu", "ag"]);
    expect(buildLiquidityNotice(null)).toBeNull();
    expect(buildLiquidityNotice({ stale: false })).toBeNull();
  });

  it("stale 时默认空并给出中文提示", () => {
    expect(defaultLiquiditySymbols(NEW_ITEMS, { stale: true, default_symbols: [] })).toEqual([]);
    expect(buildLiquidityNotice({ stale: true, stale_reason: "STALE", as_of: "2026-11-10" })).toBe(
      "流动性快照已过期（交易日 2026-11-10），默认不勾选品种，请手动选择。",
    );
    expect(buildLiquidityNotice({ stale: true, stale_reason: "NO_SNAPSHOT" })).toBe(
      "流动性数据尚未生成，默认不勾选品种，请手动选择。",
    );
    expect(buildLiquidityNotice({ stale: true, stale_reason: "MAP_UNAVAILABLE" })).toBe(
      "适当性门槛映射不可用，默认不勾选品种，请手动选择。",
    );
    expect(buildLiquidityNotice({ stale: true, stale_reason: "UNKNOWN_CODE" })).toBe(
      "流动性数据不可用，默认不勾选品种，请手动选择。",
    );
  });
});

describe("旧响应兼容（无新字段）", () => {
  const legacyItems: InstrumentItem[] = [
    instrument("rb", { liquidity_tier: "HIGH" }),
    instrument("cu", { liquidity_tier: "MEDIUM" }),
    instrument("i", { liquidity_tier: "TIER_500K" }),
    instrument("a", { liquidity_tier: "TIER_100K" }),
    instrument("jd", { liquidity_tier: "LOW" }),
    instrument("xx", { liquidity_tier: "UNKNOWN" }),
    instrument("nostier"),
  ];

  it("按旧六档展示，标题与顺序不变", () => {
    const groups = groupInstrumentsByLiquidity(legacyItems);
    expect(groups.map((group) => group.tier)).toEqual([
      "HIGH",
      "MEDIUM",
      "TIER_100K",
      "TIER_500K",
      "LOW",
      "UNKNOWN",
    ]);
    expect(groups.map((group) => group.label)).toEqual([
      "高流动性",
      "中流动性",
      "10 万门槛",
      "50 万门槛",
      "低流动性",
      "其他（数据不足）",
    ]);
    expect(groups.find((group) => group.tier === "UNKNOWN")?.symbols).toEqual(["xx", "nostier"]);
  });

  it("默认仍为高 + 中流动性", () => {
    expect(defaultLiquiditySymbols(legacyItems)).toEqual(["rb", "cu"]);
  });

  it("树使用旧分组 key，叶子不出现内部值", () => {
    const tree = buildInstrumentTree(legacyItems);
    expect(tree[0].key).toBe(`${LEGACY_GROUP_KEY_PREFIX}HIGH`);
    expect(tree[0].label).toBe("高流动性（1）");
    expect(tree[0].children?.[0]).toMatchObject({
      key: `${SYMBOL_KEY_PREFIX}rb`,
      label: "rb · rb名",
      group: null,
    });
    expect(treeKeysFromSymbols(["rb", "cu"])).toEqual(["s:rb", "s:cu"]);
    expect(symbolsFromTreeKeys(["g:RETAIL", "gt:HIGH", "s:rb", "s:cu"])).toEqual(["rb", "cu"]);
  });
});

describe("展示辅助", () => {
  it("评分格式化与原因映射不泄漏 key", () => {
    expect(formatRetailScore(12345678900)).toBe("123.46 亿");
    expect(formatRetailScore(1234500)).toBe("123.45 万");
    expect(formatRetailScore(0)).toBeNull();
    expect(formatRetailScore(null)).toBeNull();
    expect(formatRetailScore("bad")).toBeNull();
    expect(retailReasonText("NO_SCORE")).toBe("评分数据缺失");
    expect(retailReasonText("RANDOM_CODE")).toBe("参与散户组排名");
  });
});
