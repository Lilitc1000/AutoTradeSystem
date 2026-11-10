/** 回测品种分组下拉（S-09/C18）：按后端 `liquidity_tier` 分组。
 *
 *  约定（已批准设计）：
 *  - 高流动性 / 中流动性默认勾选；
 *  - TIER_100K / TIER_500K / LOW / UNKNOWN（归“其他”）默认不勾，但全部可手动勾选；
 *  - 分组标题勾选 = 全选组内品种（由 n-tree-select 的级联勾选实现）。
 *
 *  纯函数，不依赖 Vue；树节点 key 加前缀，避免分组 key 与品种同名。
 */

import type { InstrumentItem, LiquidityTier } from "../api/market";

export const LIQUIDITY_GROUP_ORDER: LiquidityTier[] = [
  "HIGH",
  "MEDIUM",
  "TIER_100K",
  "TIER_500K",
  "LOW",
  "UNKNOWN",
];

const GROUP_LABEL: Record<LiquidityTier, string> = {
  HIGH: "高流动性",
  MEDIUM: "中流动性",
  TIER_100K: "10 万门槛",
  TIER_500K: "50 万门槛",
  LOW: "低流动性",
  UNKNOWN: "其他（数据不足）",
};

const DEFAULT_SELECTED: LiquidityTier[] = ["HIGH", "MEDIUM"];

export const GROUP_KEY_PREFIX = "g:";
export const SYMBOL_KEY_PREFIX = "s:";

export interface LiquidityGroup {
  tier: LiquidityTier;
  label: string;
  symbols: string[];
}

export interface InstrumentTreeNode {
  key: string;
  label: string;
  /** 分组节点：默认展开，一眼看到可勾品种。 */
  children?: InstrumentTreeNode[];
  disabled?: boolean;
}

function _tierOf(instrument: InstrumentItem): LiquidityTier {
  const tier = instrument.liquidity_tier;
  return tier && LIQUIDITY_GROUP_ORDER.includes(tier) ? tier : "UNKNOWN";
}

/** 分组（按固定顺序；空组不返回）。 */
export function groupInstrumentsByLiquidity(instruments: InstrumentItem[]): LiquidityGroup[] {
  const buckets = new Map<LiquidityTier, string[]>();
  for (const instrument of instruments) {
    const tier = _tierOf(instrument);
    const list = buckets.get(tier) ?? [];
    list.push(instrument.symbol);
    buckets.set(tier, list);
  }
  return LIQUIDITY_GROUP_ORDER.filter((tier) => (buckets.get(tier)?.length ?? 0) > 0).map(
    (tier) => ({ tier, label: GROUP_LABEL[tier], symbols: buckets.get(tier) ?? [] }),
  );
}

/** 默认勾选品种：HIGH + MEDIUM。 */
export function defaultLiquiditySymbols(instruments: InstrumentItem[]): string[] {
  return instruments
    .filter((instrument) => DEFAULT_SELECTED.includes(_tierOf(instrument)))
    .map((instrument) => instrument.symbol);
}

/** n-tree-select 树：分组节点 + 品种叶子；默认选中项用 SYMBOL_KEY_PREFIX。 */
export function buildInstrumentTree(instruments: InstrumentItem[]): InstrumentTreeNode[] {
  return groupInstrumentsByLiquidity(instruments).map((group) => ({
    key: `${GROUP_KEY_PREFIX}${group.tier}`,
    label: `${group.label}（${group.symbols.length}）`,
    children: group.symbols.map((symbol) => {
      const item = instruments.find((row) => row.symbol === symbol);
      return {
        key: `${SYMBOL_KEY_PREFIX}${symbol}`,
        label: item?.name ? `${symbol} · ${item.name}` : symbol,
      };
    }),
  }));
}

/** 树勾选 key → 品种代码（忽略分组 key）。 */
export function symbolsFromTreeKeys(keys: string[]): string[] {
  return keys
    .filter((key) => key.startsWith(SYMBOL_KEY_PREFIX))
    .map((key) => key.slice(SYMBOL_KEY_PREFIX.length))
    .filter(Boolean);
}

/** 品种代码 → 树勾选 key（用于回填默认值）。 */
export function treeKeysFromSymbols(symbols: string[]): string[] {
  return symbols.map((symbol) => `${SYMBOL_KEY_PREFIX}${symbol}`);
}
