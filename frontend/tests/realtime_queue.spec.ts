/** 详情页实时帧合并队列（lib/realtime_queue）纯逻辑单测。
 *
 * 关注点：按 symbol/周期保留最新、乱序旧帧丢弃、final 不被 forming 覆盖、
 * 连续多根 final 全部保留（按 ts 去重/升序），flush 时 final 先于末根应用。
 */

import { describe, expect, it } from "vitest";
import type { QuoteSnapshot } from "../src/api/market";
import {
  isFinalFrame,
  mergePendingBar,
  mergePendingTick,
  pendingBarFrames,
  type PendingBar,
} from "../src/lib/realtime_queue";
import type { RealtimeBarPayload } from "../src/lib/realtime_bar";

function tick(ts: string, last: string): QuoteSnapshot {
  return {
    symbol: "rb",
    contract: "rb2701",
    ts,
    last,
    pre_settlement: "3031",
    change_pct: 0,
    source: "ctp",
    quality: "executable",
    environment: "LIVE",
    live: true,
  };
}

function bar(overrides: RealtimeBarPayload = {}): RealtimeBarPayload {
  return {
    symbol: "rb",
    interval_minutes: 1,
    ts: "2026-11-13T09:31:00",
    open: "3000",
    high: "3005",
    low: "2995",
    close: "3002",
    volume: "10",
    open_interest: "100",
    final: false,
    ...overrides,
  };
}

describe("mergePendingTick", () => {
  it("首帧直接入队；后续按 ts 保留最新", () => {
    const first = mergePendingTick(undefined, tick("2026-11-13T09:59:55", "3035"), 1);
    expect(first.dropped).toBe(0);
    expect(first.entry.tick.last).toBe("3035");

    const second = mergePendingTick(first.entry, tick("2026-11-13T09:59:56", "3036"), 2);
    expect(second.entry.tick.last).toBe("3036");
    expect(second.entry.at).toBe(2);
    // 覆盖的是队列里的旧帧（未应用过），计入丢弃。
    expect(second.dropped).toBe(1);
  });

  it("乱序旧帧不得覆盖更新的 tick", () => {
    const latest = mergePendingTick(undefined, tick("2026-11-13T09:59:56", "3036"), 1);
    const stale = mergePendingTick(latest.entry, tick("2026-11-13T09:59:55", "3035"), 2);

    expect(stale.entry.tick.last).toBe("3036");
    expect(stale.entry.at).toBe(1);
    expect(stale.dropped).toBe(1);
  });

  it("ts 缺失按最新处理（不猜、不阻塞）", () => {
    const latest = mergePendingTick(undefined, tick("2026-11-13T09:59:56", "3036"), 1);
    const unknown = mergePendingTick(latest.entry, tick("", "3037"), 2);

    expect(unknown.entry.tick.last).toBe("3037");
  });
});

describe("mergePendingBar", () => {
  it("首帧 forming 入队，无 final", () => {
    const result = mergePendingBar(undefined, bar(), 1);
    expect(result.dropped).toBe(0);
    expect(result.entry.finals).toHaveLength(0);
    expect(result.entry.latest.close).toBe("3002");
  });

  it("同 key forming 覆盖为最新（只保留末根）", () => {
    const first = mergePendingBar(undefined, bar({ close: "3002" }), 1);
    const second = mergePendingBar(first.entry, bar({ close: "3004" }), 2);

    expect(second.entry.latest.close).toBe("3004");
    expect(second.entry.finals).toHaveLength(0);
    expect(second.dropped).toBe(1);
  });

  it("final 单独保留：同 ts 后续 forming 直接丢弃", () => {
    const forming = mergePendingBar(undefined, bar({ close: "3002" }), 1);
    const final = mergePendingBar(forming.entry, bar({ close: "3008", final: true }), 2);
    expect(final.entry.finals[0]?.close).toBe("3008");
    expect(final.entry.latest.close).toBe("3008");

    const lateForming = mergePendingBar(final.entry, bar({ close: "9999" }), 3);
    expect(lateForming.entry.latest.close).toBe("3008");
    expect(lateForming.dropped).toBe(1);
  });

  it("final 之后进入下一根：final 与最新末根都保留，flush 时 final 先应用", () => {
    const forming = mergePendingBar(undefined, bar({ ts: "2026-11-13T09:31:00" }), 1);
    const final = mergePendingBar(
      forming.entry,
      bar({ ts: "2026-11-13T09:31:00", close: "3008", final: true }),
      2,
    );
    const next = mergePendingBar(
      final.entry,
      bar({ ts: "2026-11-13T09:32:00", close: "3015" }),
      3,
    );

    expect(next.entry.finals.map((frame) => frame.ts)).toEqual(["2026-11-13T09:31:00"]);
    expect(next.entry.latest.ts).toBe("2026-11-13T09:32:00");
    const frames = pendingBarFrames(next.entry);
    expect(frames.map((item) => item.ts)).toEqual([
      "2026-11-13T09:31:00",
      "2026-11-13T09:32:00",
    ]);
    expect(isFinalFrame(frames[0])).toBe(true);
  });

  it("同一轮 flush 前连续两根 final：A、B 都要在 flush 帧里", () => {
    const first = mergePendingBar(
      undefined,
      bar({ ts: "2026-11-13T09:31:00", close: "3008", final: true }),
      1,
    );
    const second = mergePendingBar(
      first.entry,
      bar({ ts: "2026-11-13T09:32:00", close: "3015", final: true }),
      2,
    );

    expect(second.entry.latest.ts).toBe("2026-11-13T09:32:00");
    const frames = pendingBarFrames(second.entry);
    expect(frames.map((item) => [item.ts, item.close])).toEqual([
      ["2026-11-13T09:31:00", "3008"],
      ["2026-11-13T09:32:00", "3015"],
    ]);
    expect(frames.every((frame) => isFinalFrame(frame))).toBe(true);
  });

  it("多根 final + 新 forming 末根：finals 全保留且按 ts 升序，latest 最后", () => {
    let entry = mergePendingBar(
      undefined,
      bar({ ts: "2026-11-13T09:31:00", close: "3008", final: true }),
      1,
    ).entry;
    entry = mergePendingBar(
      entry,
      bar({ ts: "2026-11-13T09:32:00", close: "3015", final: true }),
      2,
    ).entry;
    entry = mergePendingBar(entry, bar({ ts: "2026-11-13T09:33:00", close: "3022" }), 3).entry;

    expect(entry.finals.map((frame) => frame.ts)).toEqual([
      "2026-11-13T09:31:00",
      "2026-11-13T09:32:00",
    ]);
    expect(pendingBarFrames(entry).map((frame) => frame.ts)).toEqual([
      "2026-11-13T09:31:00",
      "2026-11-13T09:32:00",
      "2026-11-13T09:33:00",
    ]);
  });

  it("迟到 final（ts 早于末根）作为历史补丁保留", () => {
    const latest = mergePendingBar(undefined, bar({ ts: "2026-11-13T09:32:00" }), 1);
    const lateFinal = mergePendingBar(
      latest.entry,
      bar({ ts: "2026-11-13T09:31:00", close: "3008", final: true }),
      2,
    );

    expect(lateFinal.entry.latest.ts).toBe("2026-11-13T09:32:00");
    expect(lateFinal.entry.finals.map((frame) => frame.close)).toEqual(["3008"]);
    const frames = pendingBarFrames(lateFinal.entry);
    expect(frames.map((item) => item.ts)).toEqual([
      "2026-11-13T09:31:00",
      "2026-11-13T09:32:00",
    ]);
  });

  it("乱序 final：B 先到、A 迟到，flush 仍按 ts 升序应用两根", () => {
    const upper = mergePendingBar(
      undefined,
      bar({ ts: "2026-11-13T09:32:00", close: "3015", final: true }),
      1,
    );
    const lower = mergePendingBar(
      upper.entry,
      bar({ ts: "2026-11-13T09:31:00", close: "3008", final: true }),
      2,
    );

    expect(lower.entry.latest.ts).toBe("2026-11-13T09:32:00");
    expect(pendingBarFrames(lower.entry).map((frame) => frame.ts)).toEqual([
      "2026-11-13T09:31:00",
      "2026-11-13T09:32:00",
    ]);
  });

  it("同 ts final 去重：重复帧只保留一份，内容变化时以后到者为准", () => {
    const first = mergePendingBar(
      undefined,
      bar({ ts: "2026-11-13T09:31:00", close: "3008", final: true }),
      1,
    );
    const replay = mergePendingBar(
      first.entry,
      bar({ ts: "2026-11-13T09:31:00", close: "3008", final: true }),
      2,
    );
    expect(replay.entry).toBe(first.entry);
    expect(replay.dropped).toBe(1);
    expect(first.entry.finals).toHaveLength(1);

    const corrected = mergePendingBar(
      first.entry,
      bar({ ts: "2026-11-13T09:31:00", close: "3010", final: true }),
      3,
    );
    expect(corrected.entry.finals).toHaveLength(1);
    expect(corrected.entry.finals[0]?.close).toBe("3010");
    expect(corrected.entry.latest.close).toBe("3010");
    expect(pendingBarFrames(corrected.entry)).toHaveLength(1);
  });

  it("迟到旧 forming 丢弃；内容完全相同的重复帧不重复应用", () => {
    const first = mergePendingBar(undefined, bar(), 1);
    const older = mergePendingBar(first.entry, bar({ ts: "2026-11-13T09:30:00" }), 2);
    expect(older.entry).toBe(first.entry);
    expect(older.dropped).toBe(1);

    const repeated = mergePendingBar(first.entry, bar(), 3);
    expect(repeated.entry).toBe(first.entry);
    expect(repeated.dropped).toBe(1);
  });

  it("partial 缺首根即使带 final 也不算定稿", () => {
    const result = mergePendingBar(
      undefined,
      bar({ close: "3008", final: true, partial: true }),
      1,
    );
    expect(result.entry.finals).toHaveLength(0);
  });

  it("pendingBarFrames 对同一 final 帧只返回一次", () => {
    const entry: PendingBar = {
      latest: bar({ close: "3008", final: true }),
      latestAt: 1,
      finals: [bar({ close: "3008", final: true })],
    };
    // 引用不同的同 final：ts 相同不重复应用。
    expect(pendingBarFrames(entry)).toHaveLength(1);
  });
});
