/** 回测品种分组（S-09/C18）：分组顺序、默认选中、树 key 转换。 */

import { describe, expect, it } from "vitest";
import type { InstrumentItem } from "../src/api/market";
import {
  GROUP_KEY_PREFIX,
  SYMBOL_KEY_PREFIX,
  buildInstrumentTree,
  defaultLiquiditySymbols,
  groupInstrumentsByLiquidity,
  symbolsFromTreeKeys,
  treeKeysFromSymbols,
} from "../src/lib/instrumentGroups";

function instrument(symbol: string, tier?: InstrumentItem["liquidity_tier"]): InstrumentItem {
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
    liquidity_tier: tier,
  };
}

describe("流动性分组", () => {
  const items = [
    instrument("rb", "HIGH"),
    instrument("cu", "MEDIUM"),
    instrument("i", "TIER_500K"),
    instrument("a", "TIER_100K"),
    instrument("jd", "LOW"),
    instrument("xx", "UNKNOWN"),
    instrument("nostier"),
  ];

  it("固定顺序、空组不返回、缺失 tier 归 UNKNOWN", () => {
    const groups = groupInstrumentsByLiquidity(items);
    expect(groups.map((group) => group.tier)).toEqual([
      "HIGH",
      "MEDIUM",
      "TIER_100K",
      "TIER_500K",
      "LOW",
      "UNKNOWN",
    ]);
    expect(groups.find((group) => group.tier === "UNKNOWN")?.symbols).toEqual(["xx", "nostier"]);
  });

  it("默认只选 HIGH + MEDIUM", () => {
    expect(defaultLiquiditySymbols(items)).toEqual(["rb", "cu"]);
  });

  it("树节点分组 key 带前缀，默认值与品种互转", () => {
    const tree = buildInstrumentTree(items);
    expect(tree[0].key).toBe(`${GROUP_KEY_PREFIX}HIGH`);
    expect(tree[0].label).toBe("高流动性（1）");
    expect(tree[0].children?.[0]).toEqual({ key: `${SYMBOL_KEY_PREFIX}rb`, label: "rb · rb名" });
    expect(treeKeysFromSymbols(["rb", "cu"])).toEqual(["s:rb", "s:cu"]);
    expect(symbolsFromTreeKeys(["g:HIGH", "s:rb", "s:cu"])).toEqual(["rb", "cu"]);
  });
});
