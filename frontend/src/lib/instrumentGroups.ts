/** 回测/扫描品种分组（B7 / R-20 / R-21）：按交易所适当性三组 + 散户评级展示。
 *
 *  契约：
 *  - 组顺序固定为「50 万门槛 / 10 万门槛 / 散户可做 / 数据不足」，空组不返回；
 *    后端内部值 `NO_GATE` 已于 API 序列化为 `RETAIL`，前端既不接受也不展示该字样；
 *  - 只有散户组有评级（高/中/低），也只有散户组可能进入默认勾选；
 *    门槛组叶子提示「不参与默认排名」；
 *  - 默认勾选优先取 `liquidity_meta.default_symbols`（后端权威），其次取逐条
 *    `default_selected`；`stale=true` 时后端给空集合 → 默认空并提示手动选择；
 *  - 兼容：响应完全没有新字段（B7a 未上线）时按旧 `liquidity_tier` 六档分组展示，
 *    默认仍为高 + 中流动性，旧后端不会让页面崩。
 *
 *  纯函数，不依赖 Vue；树节点 key 加前缀，避免分组 key 与品种同名。
 */

import type {
  InstrumentItem,
  LiquidityGroup,
  LiquidityMeta,
  LiquidityTier,
  RetailGrade,
} from "../api/market";

export const LIQUIDITY_GROUP_ORDER: LiquidityGroup[] = [
  "GATE_500K",
  "GATE_100K",
  "RETAIL",
  "UNKNOWN",
];

/** 旧六档顺序：仅用于兼容旧响应（新后端不参与展示）。 */
export const LEGACY_TIER_ORDER: LiquidityTier[] = [
  "HIGH",
  "MEDIUM",
  "TIER_100K",
  "TIER_500K",
  "LOW",
  "UNKNOWN",
];

const GROUP_LABEL: Record<LiquidityGroup, string> = {
  GATE_500K: "50 万门槛",
  GATE_100K: "10 万门槛",
  RETAIL: "散户可做",
  UNKNOWN: "数据不足",
};

const LEGACY_TIER_LABEL: Record<LiquidityTier, string> = {
  HIGH: "高流动性",
  MEDIUM: "中流动性",
  TIER_100K: "10 万门槛",
  TIER_500K: "50 万门槛",
  LOW: "低流动性",
  UNKNOWN: "其他（数据不足）",
};

const RETAIL_GRADE_LABEL: Record<RetailGrade, string> = {
  HIGH: "高",
  MEDIUM: "中",
  LOW: "低",
  UNKNOWN: "数据不足",
};

/** 后端原因码 → 中文；未知码给通用文案，不把 key 展示给用户。 */
const RETAIL_REASON_LABEL: Record<string, string> = {
  TOP20: "散户组前 20 名",
  RANK_21_40: "散户组第 21–40 名",
  RANK_BEYOND_40: "散户组第 41 名以后",
  NO_SCORE: "评分数据缺失",
  NOT_ELIGIBLE: "不参与默认排名",
  NO_MAPPING: "未纳入适当性分组映射（请联系管理员）",
};

/** 旧六档默认集合（仅兼容旧响应）。 */
const LEGACY_DEFAULT_TIERS: LiquidityTier[] = ["HIGH", "MEDIUM"];

export const GROUP_KEY_PREFIX = "g:";
/** 旧分组 key 前缀：与新品种组 key 区分，避免回填默认值时误判。 */
export const LEGACY_GROUP_KEY_PREFIX = "gt:";
export const SYMBOL_KEY_PREFIX = "s:";

export interface InstrumentGroup {
  /** 新适当性组；旧响应为 null。 */
  group: LiquidityGroup | null;
  /** 旧六档；新响应为 null。 */
  tier: LiquidityTier | null;
  label: string;
  symbols: string[];
  items: InstrumentItem[];
}

export interface InstrumentTreeNode {
  key: string;
  label: string;
  children?: InstrumentTreeNode[];
  disabled?: boolean;
  /** 分组节点标记（叶子为 false/缺省）。 */
  isGroup?: boolean;
  /** 叶子所属新分组；旧响应为 null。 */
  group?: LiquidityGroup | null;
  /** 叶子评级（仅散户组有值，可能为 UNKNOWN）。 */
  grade?: RetailGrade | null;
  gradeLabel?: string | null;
  /** 叶子 tooltip（中文原因；不含内部枚举与审计原值）。 */
  hint?: string;
}

/** 后端内部值 `NO_GATE` 归一为 `RETAIL`（防御：即使旧 WIP 后端泄漏也不展示）。 */
export function normalizeLiquidityGroup(value: unknown): LiquidityGroup | null {
  const key = String(value ?? "")
    .trim()
    .toUpperCase();
  if (!key) return null;
  if (key === "NO_GATE") return "RETAIL";
  return LIQUIDITY_GROUP_ORDER.includes(key as LiquidityGroup)
    ? (key as LiquidityGroup)
    : null;
}

function _normalizeTier(value: unknown): LiquidityTier {
  const key = String(value ?? "")
    .trim()
    .toUpperCase();
  return LEGACY_TIER_ORDER.includes(key as LiquidityTier)
    ? (key as LiquidityTier)
    : "UNKNOWN";
}

function _normalizeGrade(value: unknown): RetailGrade {
  const key = String(value ?? "")
    .trim()
    .toUpperCase();
  return key === "HIGH" || key === "MEDIUM" || key === "LOW" ? key : "UNKNOWN";
}

/** 响应是否携带 B7 新字段；否则视为旧后端，走旧六档兼容。 */
export function hasLiquidityGroups(
  instruments: InstrumentItem[],
  meta?: LiquidityMeta | null,
): boolean {
  if (meta && typeof meta === "object") return true;
  return instruments.some(
    (instrument) =>
      normalizeLiquidityGroup(instrument.liquidity_group) !== null ||
      instrument.default_selected != null,
  );
}

/** 新分组（空组不返回）；旧响应自动转旧六档分组。 */
export function groupInstrumentsByLiquidity(
  instruments: InstrumentItem[],
  meta?: LiquidityMeta | null,
): InstrumentGroup[] {
  if (!hasLiquidityGroups(instruments, meta)) {
    return groupInstrumentsByLegacyTier(instruments);
  }
  const buckets = new Map<LiquidityGroup, InstrumentItem[]>();
  for (const instrument of instruments) {
    const group = normalizeLiquidityGroup(instrument.liquidity_group) ?? "UNKNOWN";
    const list = buckets.get(group) ?? [];
    list.push(instrument);
    buckets.set(group, list);
  }
  return LIQUIDITY_GROUP_ORDER.filter((group) => (buckets.get(group)?.length ?? 0) > 0).map(
    (group) => {
      const items = buckets.get(group) ?? [];
      return {
        group,
        tier: null,
        label: GROUP_LABEL[group],
        symbols: items.map((item) => item.symbol),
        items,
      };
    },
  );
}

/** 旧六档分组（仅旧后端兼容；B7a 上线后不再走此路径）。 */
export function groupInstrumentsByLegacyTier(instruments: InstrumentItem[]): InstrumentGroup[] {
  const buckets = new Map<LiquidityTier, InstrumentItem[]>();
  for (const instrument of instruments) {
    const tier = _normalizeTier(instrument.liquidity_tier);
    const list = buckets.get(tier) ?? [];
    list.push(instrument);
    buckets.set(tier, list);
  }
  return LEGACY_TIER_ORDER.filter((tier) => (buckets.get(tier)?.length ?? 0) > 0).map(
    (tier) => {
      const items = buckets.get(tier) ?? [];
      return {
        group: null,
        tier,
        label: LEGACY_TIER_LABEL[tier],
        symbols: items.map((item) => item.symbol),
        items,
      };
    },
  );
}

/**
 * 默认勾选品种。
 * 新后端：`liquidity_meta.default_symbols` 为权威（stale 时为空数组 → 默认空）；
 * 旧后端：高 + 中流动性（与旧行为一致）。
 */
export function defaultLiquiditySymbols(
  instruments: InstrumentItem[],
  meta?: LiquidityMeta | null,
): string[] {
  if (!hasLiquidityGroups(instruments, meta)) {
    return instruments
      .filter((instrument) =>
        LEGACY_DEFAULT_TIERS.includes(_normalizeTier(instrument.liquidity_tier)),
      )
      .map((instrument) => instrument.symbol);
  }
  const known = new Set(instruments.map((instrument) => instrument.symbol));
  if (meta && Array.isArray(meta.default_symbols)) {
    return meta.default_symbols.filter((symbol) => known.has(symbol));
  }
  return instruments
    .filter((instrument) => instrument.default_selected === true)
    .map((instrument) => instrument.symbol);
}

/** 评分原值（元）→ 可读金额；缺失/非正数返回 null。 */
export function formatRetailScore(score: number | string | null | undefined): string | null {
  const value = typeof score === "string" ? Number(score) : score;
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) return null;
  if (value >= 1e8) return `${(value / 1e8).toFixed(2)} 亿`;
  if (value >= 1e4) return `${(value / 1e4).toFixed(2)} 万`;
  return value.toFixed(2);
}

/** 原因码 → 中文文案（导出便于单测；未知码给通用文案）。 */
export function retailReasonText(reason?: string | null): string {
  const key = String(reason ?? "")
    .trim()
    .toUpperCase();
  return RETAIL_REASON_LABEL[key] ?? "参与散户组排名";
}

function _retailHint(instrument: InstrumentItem): string {
  const parts: string[] = [];
  if (instrument.retail_rank != null) {
    parts.push(`散户组第 ${instrument.retail_rank} 名`);
  } else {
    parts.push(retailReasonText(instrument.retail_reason));
  }
  const score = formatRetailScore(instrument.retail_score);
  if (score) parts.push(`评分 ${score}`);
  return parts.join(" · ");
}

function _leafNode(instrument: InstrumentItem, parent: InstrumentGroup): InstrumentTreeNode {
  const node: InstrumentTreeNode = {
    key: `${SYMBOL_KEY_PREFIX}${instrument.symbol}`,
    label: instrument.name ? `${instrument.symbol} · ${instrument.name}` : instrument.symbol,
    group: parent.group,
  };
  if (parent.group === "RETAIL") {
    const grade = _normalizeGrade(instrument.retail_grade);
    node.grade = grade;
    node.gradeLabel =
      grade === "UNKNOWN"
        ? RETAIL_GRADE_LABEL.UNKNOWN
        : (instrument.retail_grade_label ?? RETAIL_GRADE_LABEL[grade]);
    node.hint = _retailHint(instrument);
  } else if (parent.group === "UNKNOWN") {
    node.hint = retailReasonText(instrument.retail_reason ?? "NO_MAPPING");
  } else if (parent.group) {
    node.hint = "不参与默认排名";
  } else if (parent.tier) {
    node.hint = LEGACY_DEFAULT_TIERS.includes(parent.tier)
      ? "默认勾选（旧流动性分档）"
      : "不参与默认勾选（旧流动性分档）";
  }
  return node;
}

/** n-tree-select 树：分组节点 + 品种叶子；默认选中项用 SYMBOL_KEY_PREFIX。 */
export function buildInstrumentTree(
  instruments: InstrumentItem[],
  meta?: LiquidityMeta | null,
): InstrumentTreeNode[] {
  return groupInstrumentsByLiquidity(instruments, meta).map((group) => ({
    key: group.group
      ? `${GROUP_KEY_PREFIX}${group.group}`
      : `${LEGACY_GROUP_KEY_PREFIX}${group.tier}`,
    label: `${group.label}（${group.symbols.length}）`,
    isGroup: true,
    group: group.group,
    children: group.items.map((instrument) => _leafNode(instrument, group)),
  }));
}

/** 快照不可用/过期提示；正常返回 null。 */
export function buildLiquidityNotice(meta?: LiquidityMeta | null): string | null {
  if (!meta?.stale) return null;
  const reason = String(meta.stale_reason ?? "")
    .trim()
    .toUpperCase();
  const detail =
    reason === "NO_SNAPSHOT"
      ? "流动性数据尚未生成"
      : reason === "STALE"
        ? meta.as_of
          ? `流动性快照已过期（交易日 ${meta.as_of}）`
          : "流动性快照已过期"
        : reason === "CALENDAR_UNAVAILABLE"
          ? "交易日历不可用，无法判断快照时效"
          : reason === "MAP_UNAVAILABLE"
            ? "适当性门槛映射不可用"
            : "流动性数据不可用";
  return `${detail}，默认不勾选品种，请手动选择。`;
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
