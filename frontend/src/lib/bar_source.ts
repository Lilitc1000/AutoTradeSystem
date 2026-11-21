/** K 线 bar 来源/完整性展示（CTP-E，设计 §9）。
 *
 *  数据事实：canonical `md.bar.{symbol}` 每根 bar 只有一个 source；REST 历史行当前
 *  不带 source（后端 `_rows` 未输出），因此只能显示「历史」——不得把行情快照的
 *  source 或 REST 响应的数据层 source（parquet-*）当成 bar 来源。
 *
 *  徽标优先级：partial（缺首根/不完整）> provisional（tick 兜底）> 单源。
 *  LIVE 下 canonical 若是 TQ，必须显式「TQ 回退」，绝不能标成 CTP 实时。
 *  纯函数，无 Vue/DOM 依赖。
 */

import type { BarRow } from "../api/market";
import { effectiveEnvironment } from "./accountEnvironment";

export type BarSourceDisplayKey =
  | "ctp"
  | "tq"
  | "tq_fallback"
  | "tick"
  | "partial"
  | "history";

export type BarSourceTagType = "default" | "primary" | "info" | "success" | "warning" | "error";

export interface BarSourceDisplay {
  key: BarSourceDisplayKey;
  label: string;
  type: BarSourceTagType;
  /** 需要黄色/显眼提示（回退、不完整、tick 兜底）。 */
  warn: boolean;
  note: string | null;
}

/** 周期 → 中文粒度（partial 提示按周期扩展；未知 key 原样回显）。 */
const INTERVAL_TEXT: Record<string, string> = {
  "1m": "1 分钟",
  "3m": "3 分钟",
  "5m": "5 分钟",
  "15m": "15 分钟",
  "30m": "30 分钟",
  "60m": "60 分钟",
  "4h": "4 小时",
  day: "日线",
};

function intervalText(interval: string): string {
  return INTERVAL_TEXT[interval] ?? interval;
}

/** partial 提示文案：day 沿用「日线数据不完整」，其他周期写明确粒度。 */
export function barPartialHint(interval: string): string {
  const text = intervalText(interval);
  return text === "日线" ? "日线数据不完整" : `${text}数据不完整`;
}

/** 单根 bar 的来源徽标；row 缺失/无任何标记按「历史」展示（不猜实时来源）。 */
export function barSourceDisplay(
  row: BarRow | null | undefined,
  options: { environment?: unknown; interval?: string } = {},
): BarSourceDisplay {
  const interval = options.interval ?? "day";
  if (row?.partial === true) {
    return {
      key: "partial",
      label: "不完整",
      type: "warning",
      warn: true,
      note: `${barPartialHint(interval)}：缺窗口首根，开高低/成交量可能失真；完整 final 到达后消失`,
    };
  }
  if (row?.provisional === true) {
    return {
      key: "tick",
      label: "TQ",
      type: "warning",
      warn: true,
      note: "tick 兜底（非 TQ 定稿，仅供展示）",
    };
  }
  const source = row?.source ?? null;
  const live = effectiveEnvironment(options.environment) === "LIVE";
  if (source === "ctp") {
    return {
      key: "ctp",
      label: "CTP",
      type: "primary",
      warn: false,
      note: live ? "CTP 实时聚合（canonical）" : "CTP 源 bar（仿真账号仅展示）",
    };
  }
  if (source === "tq") {
    if (live) {
      return {
        key: "tq_fallback",
        label: "TQ 回退",
        type: "warning",
        warn: true,
        note: "CTP 未到，canonical 使用 TQ（实盘回退，不得当作 CTP 实时）",
      };
    }
    return {
      key: "tq",
      label: "TQ",
      type: "info",
      warn: false,
      note: "TQ 行情源（canonical）",
    };
  }
  if (source === "tdx") {
    return {
      key: "history",
      label: "历史",
      type: "default",
      warn: false,
      note: "TDX 离线补齐",
    };
  }
  return {
    key: "history",
    label: "历史",
    type: "default",
    warn: false,
    note: source === null ? "历史 K 线（来源未标注，不冒充实时）" : "旧数据未标注来源",
  };
}

/** 详情页事件提示（canonical 冲突/落盘跳过）：非阻塞，不参与刷新。 */
export interface BarEventNotice {
  kind: "conflict" | "skipped";
  symbol: string;
  ts: string | null;
  interval: string | null;
  source: string | null;
  text: string;
}

const EVENT_INTERVAL_TEXT: Record<number, string> = {
  1: "1m",
  3: "3m",
  5: "5m",
  15: "15m",
  30: "30m",
  60: "60m",
  240: "4h",
  1440: "day",
};

function _text(value: unknown): string | null {
  return typeof value === "string" && value.trim() !== "" ? value : null;
}

/** 总线事件 payload → 详情页提示；无法识别返回 null（不展示猜测文案）。 */
export function describeBarEvent(payload: unknown): BarEventNotice | null {
  if (!payload || typeof payload !== "object") return null;
  const data = payload as Record<string, unknown>;
  const symbol = _text(data.symbol);
  if (!symbol) return null;
  const ts = _text(data.ts) ?? _text(data.bar_ts);
  const source = _text(data.source);
  const minutes = Number(data.interval_minutes);
  const interval =
    _text(data.interval) ??
    (Number.isFinite(minutes) && minutes > 0 ? EVENT_INTERVAL_TEXT[minutes] ?? null : null);
  if (data.event === "BAR_PERSIST_SKIPPED_EXISTING" || "interval" in data) {
    return {
      kind: "skipped",
      symbol,
      ts,
      interval,
      source,
      text: "磁盘已有同 ts 定稿，保留原行与来源（不覆盖）",
    };
  }
  if ("action" in data && data.action === "overwrite") {
    return {
      kind: "conflict",
      symbol,
      ts,
      interval,
      source,
      text: "同 ts 行情源冲突：保留首个 canonical，迟到源已丢弃",
    };
  }
  return null;
}
