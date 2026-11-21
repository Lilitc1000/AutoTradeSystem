/** 实时 K 线合并纯函数：forming/final 更新规则（不得让 forming 覆盖 final）。 */

import { describe, expect, it } from "vitest";
import type { BarRow } from "../src/api/market";
import {
  applyRealtimeBar,
  barIntervalKey,
  BAR_FINALIZED_CAP,
  BARS_PER_KEY_CAP,
  capFinalized,
  finalizedAfterRest,
  isRealtimeBarPatch,
  isTailBarUpdate,
  MAX_BAR_KEYS,
  mergeBarsAfterRest,
  realtimeBarRow,
  type RealtimeBarPayload,
} from "../src/lib/realtime_bar";

function bar(overrides: Partial<BarRow> = {}): BarRow {
  return {
    ts: "2026-11-13T09:30:00",
    open: 3000,
    high: 3005,
    low: 2995,
    close: 3002,
    volume: 10,
    open_interest: 100,
    ...overrides,
  };
}

function payload(overrides: Partial<RealtimeBarPayload> = {}): RealtimeBarPayload {
  return {
    symbol: "rb",
    interval_minutes: 1,
    ts: "2026-11-13T09:31:00",
    open: "3002",
    high: "3008",
    low: "3000",
    close: "3006",
    volume: "12",
    open_interest: "110",
    final: false,
    ...overrides,
  };
}

describe("barIntervalKey", () => {
  it("映射后端 interval_minutes 到前端周期 key", () => {
    expect(barIntervalKey(1)).toBe("1m");
    expect(barIntervalKey(3)).toBe("3m");
    expect(barIntervalKey("5")).toBe("5m");
    expect(barIntervalKey(15)).toBe("15m");
    expect(barIntervalKey(30)).toBe("30m");
    expect(barIntervalKey(60)).toBe("60m");
    expect(barIntervalKey(240)).toBe("4h");
    expect(barIntervalKey(1440)).toBe("day");
  });

  it("未发布周期/非法值返回 null（不猜）", () => {
    expect(barIntervalKey(2)).toBeNull();
    expect(barIntervalKey(0)).toBeNull();
    expect(barIntervalKey(-1)).toBeNull();
    expect(barIntervalKey("abc")).toBeNull();
  });
});

describe("realtimeBarRow", () => {
  it("字符串数字转数值；缺失 OHLC 返回 null", () => {
    expect(realtimeBarRow(payload())).toEqual({
      ts: "2026-11-13T09:31:00",
      open: 3002,
      high: 3008,
      low: 3000,
      close: 3006,
      volume: 12,
      open_interest: 110,
    });
    expect(realtimeBarRow(payload({ close: "" }))).toBeNull();
    expect(realtimeBarRow(payload({ ts: undefined }))).toBeNull();
  });
});

describe("applyRealtimeBar", () => {
  it("没有 REST 历史时不从半根开始画", () => {
    expect(applyRealtimeBar([], payload())).toBeNull();
    expect(applyRealtimeBar(undefined, payload())).toBeNull();
  });

  it("forming 同 ts 更新末根；更大 ts 追加", () => {
    const bars = [bar()];
    const same = applyRealtimeBar(bars, payload({ ts: bar().ts, close: "3005" }));
    expect(same?.bars).toHaveLength(1);
    expect(same?.bars[0].close).toBe(3005);

    const appended = applyRealtimeBar(bars, payload());
    expect(appended?.bars).toHaveLength(2);
    expect(appended?.bars[1].ts).toBe("2026-11-13T09:31:00");
  });

  it("forming 不得覆盖已 final 的同 ts 末根", () => {
    const bars = [bar()];
    const finalized = new Set([bar().ts]);
    const result = applyRealtimeBar(
      bars,
      payload({ ts: bar().ts, close: "9999", final: false }),
      finalized,
    );
    expect(result).toBeNull();
    expect(bars[0].close).toBe(3002);
  });

  it("final 替换同 ts（TQ final 覆盖 provisional）并登记定稿", () => {
    const provisional: BarRow = { ...bar(), close: 3003 };
    const update = applyRealtimeBar(
      [provisional],
      payload({ ts: provisional.ts, close: "3010", final: true }),
      new Set([provisional.ts]),
    );
    expect(update?.bars[0].close).toBe(3010);
    expect(update?.finalized.has(provisional.ts)).toBe(true);

    // 之后同 ts forming 仍被拒绝
    expect(
      applyRealtimeBar(
        update?.bars,
        payload({ ts: provisional.ts, close: "1", final: false }),
        update?.finalized,
      ),
    ).toBeNull();
  });

  it("final 新 ts 追加并登记定稿；更早 ts 丢弃", () => {
    const bars = [bar({ ts: "2026-11-13T09:30:00" })];
    const appended = applyRealtimeBar(bars, payload({ final: true }));
    expect(appended?.bars).toHaveLength(2);
    expect(appended?.finalized.has("2026-11-13T09:31:00")).toBe(true);

    const late = applyRealtimeBar(
      bars,
      payload({ ts: "2026-11-13T09:20:00", close: "1" }),
      new Set(),
    );
    expect(late).toBeNull();
  });

  it("内容与定稿状态都未变化 → null（避免每秒无意义重绘）", () => {
    const bars = [bar()];
    const first = applyRealtimeBar(
      bars,
      payload({
        ts: bar().ts,
        open: "3000",
        high: "3005",
        low: "2995",
        close: "3002",
        volume: "10",
        open_interest: "100",
      }),
    );
    expect(first).toBeNull();
  });
});

describe("isTailBarUpdate", () => {
  it("仅末根替换/追加一根（前面保持同引用）→ true", () => {
    const first = bar({ ts: "2026-11-13T09:30:00" });
    const second = bar({ ts: "2026-11-13T09:31:00" });
    const prev = [first, second];
    expect(isTailBarUpdate(prev, [first, second, bar({ ts: "2026-11-13T09:32:00" })])).toBe(
      true,
    );
    expect(isTailBarUpdate(prev, [first, { ...second, close: 3003 }])).toBe(true);
  });

  it("REST 重载/切换周期生成全新对象 → false", () => {
    const prev = [bar()];
    expect(isTailBarUpdate(prev, [bar()])).toBe(false);
    expect(isTailBarUpdate(prev, [])).toBe(false);
    expect(isTailBarUpdate(prev, [bar(), bar(), bar()])).toBe(false);
  });

  it("迟到 final 替换历史根（末根未变）→ false，不得误判为末根增量", () => {
    const first = bar({ ts: "2026-11-13T09:30:00" });
    const second = bar({ ts: "2026-11-13T09:31:00" });
    const tail = bar({ ts: "2026-11-13T09:32:00" });
    const prev = [first, second, tail];
    const patched = [first, { ...second, close: 3010 }, tail];
    expect(isTailBarUpdate(prev, patched)).toBe(false);
  });
});

describe("isRealtimeBarPatch", () => {
  it("历史根迟到 final：长度不变且首根同引用 → true（不 resetData）", () => {
    const first = bar({ ts: "2026-11-13T09:30:00" });
    const second = bar({ ts: "2026-11-13T09:31:00" });
    const tail = bar({ ts: "2026-11-13T09:32:00" });
    expect(isRealtimeBarPatch([first, second, tail], [first, { ...second, close: 3010 }, tail])).toBe(
      true,
    );
  });

  it("REST 全量重载/追加新根 → false（必须 resetData）", () => {
    const first = bar({ ts: "2026-11-13T09:30:00" });
    const second = bar({ ts: "2026-11-13T09:31:00" });
    expect(isRealtimeBarPatch([first, second], [{ ...first }, { ...second }])).toBe(false);
    expect(isRealtimeBarPatch([first, second], [first, second, bar()])).toBe(false);
  });
});

describe("mergeBarsAfterRest", () => {
  it("旧 REST 响应不得回退 SSE 已追加的末根", () => {
    const rest = [bar({ ts: "2026-11-13T09:30:00" })];
    const live = [
      bar({ ts: "2026-11-13T09:30:00" }),
      bar({ ts: "2026-11-13T09:31:00", close: 3010 }),
    ];
    const merged = mergeBarsAfterRest(rest, live, new Set(), "2026-11-13T09:31:00");
    expect(merged).toHaveLength(2);
    expect(merged[1].ts).toBe("2026-11-13T09:31:00");
  });

  it("REST 落后时同 ts 已 SSE 定稿的根以 live 为准", () => {
    const rest = [bar({ ts: "2026-11-13T09:30:00", close: 3000 })];
    const live = [
      bar({ ts: "2026-11-13T09:30:00", close: 3005 }),
      bar({ ts: "2026-11-13T09:31:00", close: 3010 }),
    ];
    const merged = mergeBarsAfterRest(
      rest,
      live,
      new Set(["2026-11-13T09:30:00"]),
      "2026-11-13T09:31:00",
    );
    expect(merged).toHaveLength(2);
    expect(merged[0].close).toBe(3005);
  });

  it("REST 已到 SSE 水位：直接使用 REST，不重复追加", () => {
    const rest = [
      bar({ ts: "2026-11-13T09:30:00" }),
      bar({ ts: "2026-11-13T09:31:00" }),
    ];
    const live = [bar({ ts: "2026-11-13T09:30:00" }), bar({ ts: "2026-11-13T09:31:00" })];
    const merged = mergeBarsAfterRest(rest, live, new Set(), "2026-11-13T09:31:00");
    expect(merged).toHaveLength(2);
    expect(merged[0]).toBe(rest[0]);
    expect(merged[1]).toBe(rest[1]);
  });

  it("无 live/无水位时返回 REST 副本", () => {
    const rest = [bar()];
    expect(mergeBarsAfterRest(rest, undefined)).toEqual(rest);
    expect(mergeBarsAfterRest(rest, [])).toEqual(rest);
  });
});

describe("REST forming 与定稿集合", () => {
  const DAY_TS = "2026-11-16T00:00:00";

  it("REST day forming（final=false）不登记，SSE 同 ts forming 可更新", () => {
    const rest: BarRow[] = [
      bar({ ts: "2026-11-14T00:00:00" }),
      { ...bar({ ts: DAY_TS }), final: false },
    ];
    const finalized = finalizedAfterRest(rest, rest);
    expect(finalized.has(DAY_TS)).toBe(false);

    const update = applyRealtimeBar(
      rest,
      payload({ interval_minutes: 1440, ts: DAY_TS, close: "3105", final: false }),
      finalized,
    );
    expect(update?.bars[update.bars.length - 1].close).toBe(3105);
  });

  it("REST 官方 final（缺省/true）登记，SSE 同 ts forming 不得覆盖", () => {
    const rest: BarRow[] = [bar({ ts: DAY_TS })];
    const finalized = finalizedAfterRest(rest, rest);
    expect(finalized.has(DAY_TS)).toBe(true);

    expect(
      applyRealtimeBar(
        rest,
        payload({ interval_minutes: 1440, ts: DAY_TS, close: "9999", final: false }),
        finalized,
      ),
    ).toBeNull();
  });
});

describe("内存上限与定稿集合", () => {
  it("REST 合并后只登记最近窗口的 final ts，并保留 SSE 已定稿的新根", () => {
    const base = Date.parse("2026-11-13T09:00:00");
    const rest = Array.from({ length: BAR_FINALIZED_CAP + 20 }, (_, i) =>
      bar({ ts: new Date(base + i * 60_000).toISOString() }),
    );
    const liveTail = bar({ ts: new Date(base + rest.length * 60_000).toISOString(), close: 3100 });
    const merged = [...rest, liveTail];
    const finalized = finalizedAfterRest(
      merged,
      rest,
      new Set([liveTail.ts, rest[0].ts]),
    );
    expect(finalized.size).toBeLessThanOrEqual(BAR_FINALIZED_CAP);
    expect(finalized.has(liveTail.ts)).toBe(true);
    // 超出窗口的最旧定稿 ts 被裁掉
    expect(finalized.has(rest[0].ts)).toBe(false);
  });

  it("capFinalized 裁剪到固定上限", () => {
    const input = new Set(Array.from({ length: BAR_FINALIZED_CAP + 5 }, (_, i) => `t${i}`));
    const capped = capFinalized(input);
    expect(capped.size).toBe(BAR_FINALIZED_CAP);
    expect(capped.has("t0")).toBe(false);
    expect(capped.has(`t${BAR_FINALIZED_CAP + 4}`)).toBe(true);
  });

  it("内存上限常量与后端默认 limit 对齐", () => {
    expect(BARS_PER_KEY_CAP).toBe(20_000);
    expect(MAX_BAR_KEYS).toBeGreaterThanOrEqual(8);
  });
});

describe("day partial 不得覆盖 REST 完整日 K", () => {
  const DAY_TS = "2026-11-16T00:00:00";

  it("partial 同 ts 只更新 close，保留 REST 的 open/high/low/volume", () => {
    const rest: BarRow[] = [
      {
        ...bar({ ts: DAY_TS, open: 3000, high: 3100, low: 2950, close: 3050, volume: 100_000 }),
        final: false,
      },
    ];
    const update = applyRealtimeBar(
      rest,
      payload({
        interval_minutes: 1440,
        ts: DAY_TS,
        open: "3500",
        high: "3510",
        low: "3490",
        close: "3060",
        volume: "200",
        final: false,
        partial: true,
      }),
      new Set(),
    );

    expect(update?.bars).toHaveLength(1);
    const merged = update!.bars[0];
    expect(merged.close).toBe(3060);
    expect(merged.open).toBe(3000);
    expect(merged.high).toBe(3100);
    expect(merged.low).toBe(2950);
    expect(merged.volume).toBe(100_000);
    // REST 行本身完整（不因 SSE partial 被降级标记）
    expect(merged.partial).toBeUndefined();
  });

  it("partial 内容（close）无变化 → null，不重复重绘", () => {
    const rest: BarRow[] = [
      { ...bar({ ts: DAY_TS, close: 3050 }), final: false },
    ];
    expect(
      applyRealtimeBar(
        rest,
        payload({ interval_minutes: 1440, ts: DAY_TS, close: "3050", partial: true, final: false }),
        new Set(),
      ),
    ).toBeNull();
  });

  it("partial 新根追加并显式标记；即使误带 final 也不登记定稿", () => {
    const rest: BarRow[] = [bar({ ts: "2026-11-14T00:00:00" })];
    const update = applyRealtimeBar(
      rest,
      payload({
        interval_minutes: 1440,
        ts: DAY_TS,
        open: "3500",
        high: "3510",
        low: "3490",
        close: "3505",
        final: true,
        partial: true,
      }),
      new Set(),
    );

    expect(update?.bars).toHaveLength(2);
    expect(update?.bars[update.bars.length - 1].partial).toBe(true);
    expect(update?.finalized.has(DAY_TS)).toBe(false);
  });

  it("REST partial 行不登记定稿；完整 REST 行照常登记", () => {
    const partialRest: BarRow[] = [{ ...bar({ ts: DAY_TS }), final: false, partial: true }];
    expect(finalizedAfterRest(partialRest, partialRest).has(DAY_TS)).toBe(false);

    const completeRest: BarRow[] = [{ ...bar({ ts: DAY_TS }), final: false }];
    expect(finalizedAfterRest(completeRest, completeRest).has(DAY_TS)).toBe(false);

    const finalRest: BarRow[] = [bar({ ts: DAY_TS })];
    expect(finalizedAfterRest(finalRest, finalRest).has(DAY_TS)).toBe(true);
  });

  it("已 final 的同 ts 日 K 不被迟到 partial 覆盖", () => {
    const rest: BarRow[] = [bar({ ts: DAY_TS })];
    const finalized = finalizedAfterRest(rest, rest);
    expect(
      applyRealtimeBar(
        rest,
        payload({ interval_minutes: 1440, ts: DAY_TS, close: "9999", partial: true, final: false }),
        finalized,
      ),
    ).toBeNull();
  });
});

describe("mergeBarsAfterRest：partial 不覆盖正确日 K", () => {
  const DAY_TS = "2026-11-16T00:00:00";

  it("REST 同 ts partial 不得回退 SSE 已完整的日 K", () => {
    const rest: BarRow[] = [
      {
        ...bar({ ts: DAY_TS, open: 3500, high: 3518, low: 3490, close: 3510, volume: 40 }),
        final: false,
        partial: true,
      },
    ];
    const live: BarRow[] = [
      bar({ ts: DAY_TS, open: 3600, high: 3650, low: 3590, close: 3640, volume: 100 }),
    ];
    const merged = mergeBarsAfterRest(rest, live, new Set(), DAY_TS);
    expect(merged).toHaveLength(1);
    expect(merged[0].open).toBe(3600);
    expect(merged[0].high).toBe(3650);
    expect(merged[0].volume).toBe(100);
  });

  it("REST 完整日 K 不被 SSE partial 覆盖", () => {
    const rest: BarRow[] = [
      {
        ...bar({ ts: DAY_TS, open: 3600, high: 3650, low: 3590, close: 3640, volume: 100 }),
        final: false,
      },
    ];
    const live: BarRow[] = [
      {
        ...bar({ ts: DAY_TS, open: 3500, high: 3518, low: 3490, close: 3645, volume: 45 }),
        final: false,
        partial: true,
      },
    ];
    const merged = mergeBarsAfterRest(rest, live, new Set(), DAY_TS);
    expect(merged[0].open).toBe(3600);
    expect(merged[0].close).toBe(3640);
    expect(merged[0].volume).toBe(100);
  });
});

describe("CTP-E bar payload 来源字段", () => {
  it("映射 source/provisional/account_id/contract，且不把 quote source 混入", () => {
    const row = realtimeBarRow(
      payload({
        source: "ctp",
        provisional: false,
        account_id: 7,
        contract: "rb2701",
        partial: false,
      }),
    );
    expect(row).toMatchObject({
      source: "ctp",
      account_id: 7,
      contract: "rb2701",
    });
    expect(row?.provisional).toBeUndefined();
    expect(row?.partial).toBeUndefined();
  });

  it("tick provisional → TQ final 值相同也刷新来源，清除 provisional", () => {
    const bars = [
      bar({
        ts: "2026-11-13T09:31:00",
        open: 3002,
        high: 3008,
        low: 3000,
        close: 3006,
        volume: 12,
        open_interest: 110,
        source: "tick",
        provisional: true,
      }),
    ];
    const update = applyRealtimeBar(
      bars,
      payload({ final: true, source: "tq" }),
      new Set<string>(),
    );
    expect(update).not.toBeNull();
    const last = update!.bars[update!.bars.length - 1];
    expect(last.source).toBe("tq");
    expect(last.provisional).toBeUndefined();
  });

  it("partial 只更新 close，不覆盖完整 OHLCV/source", () => {
    const bars = [
      bar({ ts: "2026-11-13T09:31:00", source: "tq", volume: 99 }),
    ];
    const update = applyRealtimeBar(
      bars,
      payload({
        final: false,
        partial: true,
        source: "tick",
        open: "1",
        high: "1",
        low: "1",
        close: "3010",
        volume: "1",
      }),
      new Set<string>(),
    );
    const last = update!.bars[update!.bars.length - 1];
    expect(last.close).toBe(3010);
    expect(last.open).toBe(3000);
    expect(last.volume).toBe(99);
    expect(last.source).toBe("tq");
  });

  it("旧后端 forming 帧不带 source 时保留已加载来源", () => {
    const bars = [bar({ ts: "2026-11-13T09:31:00", source: "ctp", close: 3002 })];
    const update = applyRealtimeBar(
      bars,
      payload({ final: false, close: "3007" }),
      new Set<string>(),
    );
    expect(update!.bars[update!.bars.length - 1].source).toBe("ctp");
  });
});
