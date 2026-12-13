/** 实时 K 线合并（`md.bar.{symbol}`）：forming 更新末根，final 替换/追加。
 *
 * 后端 payload 契约（`tq_stream._payload_from_bar` / `_bar_payload`）：
 *  - `symbol`、`interval_minutes`、`ts`、OHLCV、`open_interest`；
 *  - `final: bool` 必带：true = 定稿，false = forming（只展示，不驱动策略）；
 *  - 缺 `final` 按非终态处理（fail-closed）。
 *
 * 合并规则（不依赖 Vue/DOM，单测直接覆盖）：
 *  1. 只在已有历史 bars 上合并——没有 REST 历史时不悄悄从半根开始画；
 *  2. forming 与末根同 ts → 替换末根；ts 更大 → 追加新根；更小 → 丢弃（迟到帧）；
 *  3. final 与末根同 ts → 替换（TQ final 后到可覆盖 tick provisional）；更大 → 追加；
 *  4. **一旦某 ts 已 final，后续同 ts 的 forming 一律忽略**，不得把定稿末根改回
 *     forming 值（F-82）。
 *  5. REST 行默认视为 final，但 `final: false`（day forming）不登记定稿——
 *     盘中从 1m 聚合的日 K 仍会被 SSE forming 更新，不能被旧 REST 锁死。
 *  6. `partial: true`（day 缺窗口首根）只展示：不得覆盖 REST 已有的
 *     open/high/low/volume（REST 从本地完整 1m 聚合，SSE 启动 seed 可能缺首根），
 *     同 ts 只接受更实时的 close，并保留 partial 标记给页面提示。
 */

import type { BarRow, BarSource } from "../api/market";

/** 单个 key 的 K 线默认页/尾部窗口大小：首屏 `loadBars` 只拉这么多。
 *  不是内存上限——用户滚到更早历史后 store 可继续向前追加（见 HARD_CAP）。 */
export const BARS_PER_KEY_CAP = 20_000;
/** 单个 key 的 K 线内存硬上限：详情页允许加载完整历史（1m 约 177k），
 *  300k 只作失控保护；SSE 末根追加与向前分页都不得把已加载历史裁掉。 */
export const BARS_PER_KEY_HARD_CAP = 300_000;
/** 每 key 保留的已定稿 ts 数量：只需覆盖迟到 forming 的窗口，不必登记全部历史。 */
export const BAR_FINALIZED_CAP = 256;
/** 同一 store 内 bars key 数量上限（多品种 × 多周期）；超出淘汰最久未访问的 key。 */
export const MAX_BAR_KEYS = 32;

/** 后端 `interval_minutes` → 前端 K 线周期 key。
 *  覆盖页面全部周期（1m/3m/5m/15m/30m/60m/4h/day）。 */
const INTERVAL_KEY_BY_MINUTES: Record<number, string> = {
  1: "1m",
  3: "3m",
  5: "5m",
  15: "15m",
  30: "30m",
  60: "60m",
  240: "4h",
  1440: "day",
};

/** 实时 bar payload（字符串数字，与后端 JSON 契约一致）。 */
export interface RealtimeBarPayload {
  symbol?: string;
  interval_minutes?: number | string;
  ts?: string;
  open?: number | string;
  high?: number | string;
  low?: number | string;
  close?: number | string;
  volume?: number | string;
  open_interest?: number | string | null;
  final?: boolean | null;
  /** 缺首根/不完整（后端 2026-11-17 day；CTP-E 起其他周期也可能）→ 只展示。 */
  partial?: boolean | null;
  /** tick 兜底行（只展示、不驱动策略）。 */
  provisional?: boolean | null;
  /** 该根 bar 单源：ctp|tq|tick|tdx|legacy（未知值不猜，丢弃）。 */
  source?: string | null;
  /** CTP 源 bar 的账号/合约；非 CTP 行缺失。 */
  account_id?: number | null;
  contract?: string | null;
}

/** 后端 source 值收窄；未知值返回 null（fail-closed，不把脏值当来源展示）。 */
export function normalizeBarSource(value: unknown): BarSource | null {
  if (typeof value !== "string") return null;
  const key = value.trim().toLowerCase();
  if (key === "ctp" || key === "tq" || key === "tick" || key === "tdx" || key === "legacy") {
    return key;
  }
  return null;
}

function _accountId(value: unknown): number | null {
  const parsed = typeof value === "string" && value.trim() !== "" ? Number(value) : value;
  return typeof parsed === "number" && Number.isInteger(parsed) && parsed > 0 ? parsed : null;
}

/** 合并结果：`bars`/`finalized` 均为新对象或原引用；null = 本次不改。 */
export interface RealtimeBarUpdate {
  bars: BarRow[];
  finalized: Set<string>;
}

export function barIntervalKey(minutes: unknown): string | null {
  const value = Number(minutes);
  if (!Number.isFinite(value) || value <= 0) return null;
  return INTERVAL_KEY_BY_MINUTES[value] ?? null;
}

function _num(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function _sameBar(left: BarRow, right: BarRow): boolean {
  return (
    left.ts === right.ts &&
    left.open === right.open &&
    left.high === right.high &&
    left.low === right.low &&
    left.close === right.close &&
    left.volume === right.volume &&
    left.open_interest === right.open_interest &&
    // 来源/临时态也是展示信息：tick provisional → TQ final 值相同也必须刷新徽标。
    left.source === right.source &&
    left.provisional === right.provisional &&
    left.partial === right.partial &&
    left.account_id === right.account_id &&
    left.contract === right.contract
  );
}

/** payload → BarRow；字段缺失/非法返回 null（不猜价格）。 */
export function realtimeBarRow(payload: RealtimeBarPayload): BarRow | null {
  const ts = typeof payload.ts === "string" ? payload.ts : "";
  const open = _num(payload.open);
  const high = _num(payload.high);
  const low = _num(payload.low);
  const close = _num(payload.close);
  if (!ts || open === null || high === null || low === null || close === null) return null;
  const volume = _num(payload.volume);
  const openInterest = _num(payload.open_interest);
  const row: BarRow = {
    ts,
    open,
    high,
    low,
    close,
    volume: volume === null ? 0 : volume,
    open_interest: openInterest,
  };
  // 只在显式 true 时带字段：REST/普通 forming 行保持原结构（不污染相等比较）
  if (payload.partial === true) row.partial = true;
  if (payload.provisional === true) row.provisional = true;
  const source = normalizeBarSource(payload.source);
  if (source !== null) row.source = source;
  const accountId = _accountId(payload.account_id);
  if (accountId !== null) row.account_id = accountId;
  if (typeof payload.contract === "string" && payload.contract.trim() !== "") {
    row.contract = payload.contract;
  }
  return row;
}

/**
 * 把一条实时 bar 合并进序列。
 *
 * @param bars     当前 REST 历史（按 ts 升序）；空数组时不合并
 * @param payload  后端实时 bar
 * @param finalized 已定稿 ts 集合（调用方按 `${symbol}@${interval}` 保存）
 */
export function applyRealtimeBar(
  bars: readonly BarRow[] | undefined,
  payload: RealtimeBarPayload,
  finalized: ReadonlySet<string> = new Set<string>(),
): RealtimeBarUpdate | null {
  if (!bars || bars.length === 0) return null;
  const incoming = realtimeBarRow(payload);
  if (!incoming) return null;
  // partial 是「缺首根」的展示态：即使 payload 误带 final=true，也不得登记定稿。
  const isPartial = payload.partial === true;
  const isFinal = payload.final === true && !isPartial;

  let index = -1;
  for (let i = bars.length - 1; i >= 0; i -= 1) {
    if (bars[i].ts === incoming.ts) {
      index = i;
      break;
    }
  }

  if (index >= 0) {
    const previous = bars[index];
    if (!isFinal && finalized.has(incoming.ts)) return null; // forming 不得覆盖 final
    if (isPartial) {
      // day 缺窗口首根：open/high/low/volume 失真，不得覆盖 REST 已有完整
      // 1m 聚合值；只接受更实时的 close，并保留/继承 partial 标记。
      const patched: BarRow = { ...previous, close: incoming.close };
      if (previous.partial === true) patched.partial = true;
      // partial 只补缺失的来源元信息；已有的 source/contract 不覆盖，价格字段不动。
      if (patched.source === undefined || patched.source === null) {
        if (incoming.source !== undefined) patched.source = incoming.source;
      }
      if (!patched.contract && incoming.contract) patched.contract = incoming.contract;
      if (_sameBar(previous, patched)) return null;
      const next = [...bars];
      next[index] = patched;
      return { bars: next, finalized: new Set(finalized) };
    }
    // 旧后端 forming 帧可能不带 source：保留已加载行的单源标记，避免徽标退回「历史」。
    if (incoming.source === undefined && previous.source !== undefined) {
      incoming.source = previous.source;
    }
    if (!incoming.contract && previous.contract) incoming.contract = previous.contract;
    if (incoming.account_id == null && previous.account_id != null) {
      incoming.account_id = previous.account_id;
    }
    if (_sameBar(previous, incoming)) {
      // 内容相同：final 首次到达仍需登记（其余字段不触发重绘）。
      if (isFinal && !finalized.has(incoming.ts)) {
        const nextFinalized = new Set(finalized);
        nextFinalized.add(incoming.ts);
        return { bars: [...bars], finalized: nextFinalized };
      }
      return null;
    }
    const next = [...bars];
    next[index] = incoming;
    const nextFinalized = new Set(finalized);
    if (isFinal) nextFinalized.add(incoming.ts);
    return { bars: next, finalized: nextFinalized };
  }

  const last = bars[bars.length - 1];
  if (_tsMs(incoming.ts) <= _tsMs(last.ts)) return null; // 迟到/历史帧不改当前序列
  const nextFinalized = new Set(finalized);
  if (isFinal) nextFinalized.add(incoming.ts);
  return { bars: [...bars, incoming], finalized: nextFinalized };
}

/** ISO/naive 时间 → epoch；非法按 -Infinity（任何合法 ts 都比它新）。 */
export function barTsMs(ts: string): number {
  const value = Date.parse(ts);
  return Number.isFinite(value) ? value : Number.NEGATIVE_INFINITY;
}

const _tsMs = barTsMs;

/**
 * props.bars 是否只是末根更新/追加一根（实时 bar 特征）：
 * 前面所有 bar 必须是同一对象引用，且末根确实发生变化。REST 重载/切换周期会生成
 * 全新对象，必须走 `resetData()` 而不是增量推送。
 *
 * 注意：klinecharts v10 `subscribeBar` 只能更新末根；历史根（迟到 final）即使
 * 保持前面引用不变，也不能走本函数，否则末根推送会掩盖历史修改。
 */
export function isTailBarUpdate(prev: readonly BarRow[], next: readonly BarRow[]): boolean {
  if (next.length === 0) return false;
  if (next.length < prev.length || next.length - prev.length > 1) return false;
  // 只有一根时无法用前缀判断替换/重载，按同引用保守处理（新对象 → resetData）。
  if (next.length === prev.length && prev.length === 1) return prev[0] === next[0];
  if (next.length === prev.length) {
    // 末根未变化（历史补丁）不是增量更新
    if (prev[prev.length - 1] === next[next.length - 1]) return false;
    for (let i = 0; i < prev.length - 1; i += 1) {
      if (prev[i] !== next[i]) return false;
    }
    return true;
  }
  // 追加一根：全部旧元素必须同引用。
  for (let i = 0; i < prev.length; i += 1) {
    if (prev[i] !== next[i]) return false;
  }
  return true;
}

/**
 * 是否是对既有序列的「实时补丁」而非全量重载（长度不变、首根同引用、至少一根变化）。
 *
 * 用于迟到 final 修改历史根：klinecharts v10 没有历史根增量 API，重置会丢缩放；
 * 调用方据此只同步本地 dataRef、保留视窗，等下一次 REST 全量重载。
 * REST 响应会为每根生成全新对象，首根引用不同 → false → 正常 resetData。
 */
export function isRealtimeBarPatch(prev: readonly BarRow[], next: readonly BarRow[]): boolean {
  if (prev.length === 0 || next.length !== prev.length) return false;
  if (prev[0] !== next[0]) return false;
  for (let i = 0; i < next.length; i += 1) {
    if (prev[i] !== next[i]) return true;
  }
  return false;
}

/**
 * REST 响应与 SSE 已更新序列合并：旧 REST 不得回退 SSE 已推进的末根。
 *
 * - REST 末根不晚于 SSE 水位（`liveTs`）时视为当前响应，直接使用 REST；
 * - REST 落后时：同 ts 且已 SSE 定稿的根以 live 为准（REST 可能是 final 落盘前的旧读取），
 *   并把 live 中晚于 REST 末根的根追加回来；
 * - 没有 REST 历史时保持空（不从半根开始画）。
 */
export function mergeBarsAfterRest(
  rest: readonly BarRow[],
  live: readonly BarRow[] | undefined,
  finalized: ReadonlySet<string> = new Set<string>(),
  liveTs: string | null = null,
): BarRow[] {
  if (!live || live.length === 0) return [...rest];
  const restLast = rest.length > 0 ? rest[rest.length - 1] : null;
  const liveLast = live[live.length - 1];
  const restLastMs = restLast ? _tsMs(restLast.ts) : Number.NEGATIVE_INFINITY;
  const liveLastMs = _tsMs(liveLast.ts);
  const waterMs = liveTs === null ? Number.NEGATIVE_INFINITY : _tsMs(liveTs);
  // REST 同 ts 只是 partial（缺首根失真）、SSE 已给出完整值：不能提前采用 REST。
  const restPartialStale =
    restLast !== null &&
    restLast.ts === liveLast.ts &&
    restLast.partial === true &&
    liveLast.partial !== true;
  // REST 已到 SSE 水位（或没有水位但末根不落后）：以 REST 为准。
  if (Math.max(waterMs, liveLastMs) <= restLastMs && !restPartialStale) {
    return [...rest];
  }

  const result = [...rest];
  const liveByTs = new Map(live.map((bar) => [bar.ts, bar]));
  // 已 SSE 定稿的同 ts 根优先：避免旧 REST 把 final 收盘价改回旧值。
  // REST partial（缺首根、OHLCV 失真）而 SSE 同 ts 已完整 → 以 SSE 为准，
  // 不能让一次 bars 重载把正确日 K 回退成 partial 值。
  for (let i = 0; i < result.length; i += 1) {
    const bar = result[i];
    const liveBar = liveByTs.get(bar.ts);
    if (!liveBar || _sameBar(bar, liveBar)) continue;
    const liveWins =
      finalized.has(bar.ts) || (bar.partial === true && liveBar.partial !== true);
    if (liveWins) result[i] = liveBar;
  }
  let lastMs = result.length > 0 ? _tsMs(result[result.length - 1].ts) : restLastMs;
  for (const bar of live) {
    const ms = _tsMs(bar.ts);
    if (ms > lastMs) {
      result.push(bar);
      lastMs = ms;
    }
  }
  return result;
}

/** REST 重载后的已定稿集合：REST 历史都算 final，SSE final 保留；只留最近一窗口。
 *
 *  例外：REST 行的 `final: false` 是 day forming（从 1m 聚合，盘中仍会变化），
 *  不得登记为定稿，否则同 ts 的 SSE forming 会被当成“覆盖 final”而丢弃。
 */
export function finalizedAfterRest(
  merged: readonly BarRow[],
  rest: readonly BarRow[],
  previous: ReadonlySet<string> = new Set<string>(),
): Set<string> {
  const restFinal = new Map<string, boolean>();
  for (const bar of rest) restFinal.set(bar.ts, bar.final !== false);
  const result = new Set<string>();
  const start = Math.max(0, merged.length - BAR_FINALIZED_CAP);
  for (let i = start; i < merged.length; i += 1) {
    const ts = merged[i].ts;
    // partial（缺首根 day forming）只展示：无论 final 字段如何都不得登记定稿
    if (merged[i].partial === true) continue;
    if (restFinal.get(ts) === true || previous.has(ts)) result.add(ts);
  }
  return result;
}

/**
 * 把更早一页前置到现有序列（REST `before` 分页）：按 ts 升序、去重。
 *
 * - 只接受严格早于现有首根的页——后端 `before` 是开区间，重叠行保守丢弃；
 * - 同 ts 保留现有对象（SSE 已更新的末根/行不得被旧 REST 覆盖）；
 * - 返回新数组，调用方按 key 就地写（不得整体替换 bars.value）。
 */
export function prependOlderBars(
  existing: readonly BarRow[] | undefined,
  older: readonly BarRow[],
): BarRow[] {
  if (!existing || existing.length === 0) return [...older];
  if (older.length === 0) return [...existing];
  const firstMs = _tsMs(existing[0].ts);
  const page = older.filter((bar) => _tsMs(bar.ts) < firstMs);
  if (page.length === 0) return [...existing];
  page.sort((left, right) => _tsMs(left.ts) - _tsMs(right.ts));
  const deduped: BarRow[] = [];
  let previousMs = Number.NEGATIVE_INFINITY;
  for (const bar of page) {
    const ms = _tsMs(bar.ts);
    if (ms === previousMs) continue;
    deduped.push(bar);
    previousMs = ms;
  }
  return deduped.concat(existing as BarRow[]);
}

/**
 * REST 尾部重载不得丢弃已向前加载的更早历史。
 *
 * `mergeBarsAfterRest` 只保证「尾部不落后 SSE」，当 `existing` 比 REST 页更长时
 * 会直接返回 REST 页。这里把 existing 中严格早于 REST 页首根的部分拼回去；
 * existing 没有更早历史时等价于 `[...tail]`。
 */
export function mergeLoadedHistory(
  existing: readonly BarRow[] | undefined,
  tail: readonly BarRow[],
): BarRow[] {
  if (!existing || existing.length === 0) return [...tail];
  if (tail.length === 0) return [...existing];
  const tailHeadMs = _tsMs(tail[0].ts);
  // existing 按 ts 升序：二分找第一个 >= tail 首根的索引。
  let low = 0;
  let high = existing.length;
  while (low < high) {
    const mid = (low + high) >> 1;
    if (_tsMs(existing[mid].ts) < tailHeadMs) low = mid + 1;
    else high = mid;
  }
  if (low === 0) return [...tail];
  return existing.slice(0, low).concat(tail);
}

/** 内存硬上限：只保留最新的一段（向前分页/末根追加都不会主动触发）。 */
export function capBarsHistory(bars: BarRow[]): BarRow[] {
  if (bars.length <= BARS_PER_KEY_HARD_CAP) return bars;
  return bars.slice(bars.length - BARS_PER_KEY_HARD_CAP);
}

/** 已定稿集合封顶：只保留最近插入的一窗口，避免长期实时运行无限增长。 */
export function capFinalized(finalized: ReadonlySet<string>): Set<string> {
  if (finalized.size <= BAR_FINALIZED_CAP) return finalized as Set<string>;
  return new Set([...finalized].slice(-BAR_FINALIZED_CAP));
}
