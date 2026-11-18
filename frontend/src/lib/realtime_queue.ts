/** 详情页实时帧合并队列的纯逻辑（无 Vue/DOM 依赖，单测直接覆盖）。
 *
 * 背景：夜盘 `md.tick.{symbol}` 每秒数十帧、`md.bar.{symbol}` 每个周期都推，
 * 逐帧同步 `_applyTick/_applyBar` 会反复触发 quotes/tickSeries/bars 的响应式写入，
 * 主线程被 Vue 重渲染拖住。这里只做「按 symbol / symbol@interval 保留最新」的入队合并：
 *
 *  - tick：同一品种只保留 ts 最新的一帧（乱序旧帧丢弃），分时曲线由最新快照续画；
 *  - bar：同一 key 保留「未应用的 final 列表 + 最新一帧」。final 是定稿，不能被
 *    随后到达的 forming 覆盖；最新帧保证末根 close 跟手。
 *
 * final 不是单槽：一轮 flush 之间可能连续定稿多根（A final → B final，甚至 A/B/C），
 * 只保留最后一个会把前面的定稿帧永久丢掉。因此按 ts 去重存列表，flush 时按 ts
 * 升序应用全部 final，最后再应用 latest；同 ts 重复 final 只应用一次。
 *
 * 合并只发生在「入队」层，数据本身（final/末根）不丢；REST 重载仍是最终一致性来源。
 */
import type { QuoteSnapshot } from "../api/market";
import { quoteTsMs } from "./quote";
import { barTsMs, type RealtimeBarPayload } from "./realtime_bar";

export interface PendingTick {
  tick: QuoteSnapshot;
  /** 入队时刻（epoch ms），用于诊断 maxLag。 */
  at: number;
}

export interface PendingBar {
  /** 最新一帧：保留末根 close/forming 的跟手更新（可能本身就是某根 final）。 */
  latest: RealtimeBarPayload;
  latestAt: number;
  /** 尚未应用的 final 帧：按 ts 升序、同 ts 去重（后到的 final 覆盖先到的）。 */
  finals: RealtimeBarPayload[];
}

export interface MergeResult<T> {
  entry: T;
  /** 本次被覆盖/丢弃的帧数（诊断计数用）。 */
  dropped: number;
}

/** final 的判定与 store 合并口径一致：partial 缺首根不算定稿。 */
export function isFinalFrame(payload: RealtimeBarPayload): boolean {
  return payload.final === true && payload.partial !== true;
}

function _barSignature(payload: RealtimeBarPayload): string {
  return [
    payload.ts ?? "",
    payload.open ?? "",
    payload.high ?? "",
    payload.low ?? "",
    payload.close ?? "",
    payload.volume ?? "",
    payload.open_interest ?? "",
    payload.final === true ? 1 : 0,
    payload.partial === true ? 1 : 0,
  ].join("|");
}

function _sameTs(left: RealtimeBarPayload, ms: number): boolean {
  return barTsMs(left.ts ?? "") === ms;
}

/** 按 ts 去重并保持升序插入；同 ts 的旧 final 被新帧替换（后到内容更完整）。 */
function _upsertFinal(
  finals: readonly RealtimeBarPayload[],
  payload: RealtimeBarPayload,
): RealtimeBarPayload[] {
  const ms = barTsMs(payload.ts ?? "");
  const next = finals.filter((frame) => !_sameTs(frame, ms));
  let index = 0;
  while (index < next.length && barTsMs(next[index].ts ?? "") < ms) index += 1;
  next.splice(index, 0, payload);
  return next;
}

function _finalAt(
  finals: readonly RealtimeBarPayload[],
  ms: number,
): RealtimeBarPayload | null {
  for (const frame of finals) if (_sameTs(frame, ms)) return frame;
  return null;
}

/** tick 入队：同品种保留 ts 最新；时间缺失按「最新」处理（不猜、不阻塞）。 */
export function mergePendingTick(
  prev: PendingTick | undefined,
  tick: QuoteSnapshot,
  at: number,
): MergeResult<PendingTick> {
  if (!prev) return { entry: { tick, at }, dropped: 0 };
  const prevMs = quoteTsMs(prev.tick.ts);
  const nextMs = quoteTsMs(tick.ts);
  // 乱序帧：已有更新的 tick 时旧帧不得覆盖（否则会把价格/分时拉回旧值）。
  if (prevMs !== null && nextMs !== null && nextMs < prevMs) {
    return { entry: prev, dropped: 1 };
  }
  return { entry: { tick, at }, dropped: 1 };
}

/** bar 入队：同一 key 累积未应用 final（按 ts 去重），末根始终保留最新帧。 */
export function mergePendingBar(
  prev: PendingBar | undefined,
  payload: RealtimeBarPayload,
  at: number,
): MergeResult<PendingBar> {
  const isFinal = isFinalFrame(payload);
  const incomingMs = barTsMs(payload.ts ?? "");
  if (!prev) {
    return {
      entry: {
        latest: payload,
        latestAt: at,
        finals: isFinal ? [payload] : [],
      },
      dropped: 0,
    };
  }
  const latestMs = barTsMs(prev.latest.ts ?? "");

  if (!isFinal) {
    // 同 ts 已 final：forming 无论内容如何都不再应用（applyRealtimeBar 也会拦，
    // 这里提前丢，省一次 flush 预算）。
    if (_finalAt(prev.finals, incomingMs) !== null) {
      return { entry: prev, dropped: 1 };
    }
    if (incomingMs < latestMs) return { entry: prev, dropped: 1 };
    // 帧内容完全一致（连接重放/重复推送）：不重复应用。
    if (_barSignature(prev.latest) === _barSignature(payload)) {
      return { entry: prev, dropped: 1 };
    }
    return {
      entry: { latest: payload, latestAt: at, finals: prev.finals },
      dropped: 1,
    };
  }

  // final：同 ts 已经入队且内容一致 → 重放，丢弃；内容不同 → 用新帧替换。
  const existing = _finalAt(prev.finals, incomingMs);
  if (existing !== null && _barSignature(existing) === _barSignature(payload)) {
    return { entry: prev, dropped: 1 };
  }
  const finals = _upsertFinal(prev.finals, payload);
  // 迟到 final（ts 早于末根）只补历史，不改变 latest；正常 final / 同 ts 定稿
  // 直接成为 latest，保证末根跟手。
  if (incomingMs < latestMs) {
    return { entry: { ...prev, finals }, dropped: 1 };
  }
  return { entry: { latest: payload, latestAt: at, finals }, dropped: 1 };
}

/** flush 时要按顺序应用的帧：先全部未应用 final（ts 升序、同 ts 只一次），再末根。 */
export function pendingBarFrames(entry: PendingBar): RealtimeBarPayload[] {
  const latestMs = barTsMs(entry.latest.ts ?? "");
  const frames = entry.finals.filter((frame) => !_sameTs(frame, latestMs));
  // finals 入队时已有序；这里保底排序，防止外部构造/旧状态导致顺序错乱。
  frames.sort((left, right) => barTsMs(left.ts ?? "") - barTsMs(right.ts ?? ""));
  frames.push(entry.latest);
  return frames;
}
