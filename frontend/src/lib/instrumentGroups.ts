/** 回测/扫描品种分组：按交易所适当性三组 + 散户评级展示。
 *
 *  契约：
 *  - 组顺序固定为「50 万门槛 / 10 万门槛 / 散户可做 / 数据不足」，空组不返回；
 *    后端内部值 `NO_GATE` 已于 API 序列化为 `RETAIL`，前端既不接受也不展示该字样；
 *  - 只有散户组有评级（高/中/低），也只有散户组可能进入默认勾选；
 *    门槛组叶子提示「不参与默认排名」；
 *  - 默认勾选优先取 `liquidity_meta.default_symbols`（后端权威），其次取逐条
 *    `default_selected`；`stale=true` 时后端给空集合 → 默认空并提示手动选择。
 *
 *  纯函数，不依赖 Vue；树节点 key 加前缀，避免分组 key 与品种同名。
 */

import type {
  InstrumentItem,
  LiquidityGroup,
  LiquidityMeta,
  RetailGrade,
} from "../api/market";

export const LIQUIDITY_GROUP_ORDER: LiquidityGroup[] = [
  "GATE_500K",
  "GATE_100K",
  "RETAIL",
  "UNKNOWN",
];

const GROUP_LABEL: Record<LiquidityGroup, string> = {
  GATE_500K: "50 万门槛",
  GATE_100K: "10 万门槛",
  RETAIL: "散户可做",
  UNKNOWN: "数据不足",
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

export const GROUP_KEY_PREFIX = "g:";
export const SYMBOL_KEY_PREFIX = "s:";

export interface InstrumentGroup {
  group: LiquidityGroup;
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
  /** 叶子所属分组。 */
  group?: LiquidityGroup | null;
  /** 叶子评级（仅散户组有值，可能为 UNKNOWN）。 */
  grade?: RetailGrade | null;
  gradeLabel?: string | null;
  /** 叶子 tooltip（中文原因；不含内部枚举与审计原值）。 */
  hint?: string;
}

/** 后端内部值 `NO_GATE` 由 API 序列化为 `RETAIL`；这里再防御一次。 */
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

function _normalizeGrade(value: unknown): RetailGrade {
  const key = String(value ?? "")
    .trim()
    .toUpperCase();
  return key === "HIGH" || key === "MEDIUM" || key === "LOW" ? key : "UNKNOWN";
}

/** 按适当性分组（空组不返回）。 */
export function groupInstrumentsByLiquidity(instruments: InstrumentItem[]): InstrumentGroup[] {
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
        label: GROUP_LABEL[group],
        symbols: items.map((item) => item.symbol),
        items,
      };
    },
  );
}

/** 默认勾选品种：`liquidity_meta.default_symbols` 为权威（stale 时为空数组）。 */
export function defaultLiquiditySymbols(
  instruments: InstrumentItem[],
  meta?: LiquidityMeta | null,
): string[] {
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
  } else {
    node.hint = "不参与默认排名";
  }
  return node;
}

/** n-tree-select 树：分组节点 + 品种叶子；默认选中项用 SYMBOL_KEY_PREFIX。 */
export function buildInstrumentTree(instruments: InstrumentItem[]): InstrumentTreeNode[] {
  return groupInstrumentsByLiquidity(instruments).map((group) => ({
    key: `${GROUP_KEY_PREFIX}${group.group}`,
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
