/** S-07 成交标记纯函数：当前周期对齐、买卖/平多平空标签与颜色、品种过滤。 */

import { describe, expect, it } from "vitest";
import {
  alignTradeTsToBar,
  buildTradeMarkers,
  locateTradeBar,
  tradeMarkerLabel,
  tradeMarkerTone,
} from "../src/lib/trade_markers";

const BARS = [
  { ts: "2026-11-10T09:00:00" },
  { ts: "2026-11-10T09:01:00" },
  { ts: "2026-11-10T09:02:00" },
];

describe("alignTradeTsToBar（按当前周期定位）", () => {
  it("落在不晚于成交时间的最后一根 bar", () => {
    expect(alignTradeTsToBar(BARS, "2026-11-10T09:01:30")).toBe("2026-11-10T09:01:00");
    expect(alignTradeTsToBar(BARS, "2026-11-10T09:02:00")).toBe("2026-11-10T09:02:00");
  });

  it("盘中成交晚于最后一根时归到最后一根", () => {
    expect(alignTradeTsToBar(BARS, "2026-11-10T09:05:00")).toBe("2026-11-10T09:02:00");
  });

  it("早于第一根 bar 的成交不画（不吸附到图外/第一根）", () => {
    expect(alignTradeTsToBar(BARS, "2026-11-10T08:59:59")).toBeNull();
  });

  it("空 bars / 非法时间返回 null", () => {
    expect(alignTradeTsToBar([], "2026-11-10T09:01:00")).toBeNull();
    expect(alignTradeTsToBar(BARS, "not-a-time")).toBeNull();
  });
});

describe("locateTradeBar（视窗定位，允许早于首根）", () => {
  it("范围内按不晚于成交时间的 bar 定位", () => {
    expect(locateTradeBar(BARS, "2026-11-10T09:01:30")).toBe("2026-11-10T09:01:00");
  });

  it("早于首根时定位最近的首根；晚于末根定位末根", () => {
    expect(locateTradeBar(BARS, "2026-11-01T09:00:00")).toBe("2026-11-10T09:00:00");
    expect(locateTradeBar(BARS, "2026-11-11T09:00:00")).toBe("2026-11-10T09:02:00");
  });

  it("空 bars / 非法时间返回 null（不猜位置）", () => {
    expect(locateTradeBar([], "2026-11-10T09:01:00")).toBeNull();
    expect(locateTradeBar(BARS, "not-a-time")).toBeNull();
  });
});

describe("tradeMarkerLabel（平多/平空区分）", () => {
  it("开仓按报单方向显示买卖", () => {
    expect(tradeMarkerLabel("LONG", "OPEN")).toBe("买");
    expect(tradeMarkerLabel("SHORT", "OPEN")).toBe("卖");
  });

  it("平仓按报单方向反推持仓：SHORT=平多，LONG=平空", () => {
    expect(tradeMarkerLabel("SHORT", "CLOSE")).toBe("平多");
    expect(tradeMarkerLabel("LONG", "CLOSE")).toBe("平空");
    expect(tradeMarkerLabel("SHORT", "CLOSE_TODAY")).toBe("平多");
    expect(tradeMarkerLabel("LONG", "CLOSE_YESTERDAY")).toBe("平空");
  });

  it("换月/未知显示中性文案", () => {
    expect(tradeMarkerLabel("ROLL", "ROLL")).toBe("换");
    expect(tradeMarkerLabel(null, null)).toBe("换");
  });
});

describe("tradeMarkerTone（买红卖绿平灰）", () => {
  it("开仓买红卖绿、平仓灰、换月橙", () => {
    expect(tradeMarkerTone("LONG", "OPEN")).toBe("up");
    expect(tradeMarkerTone("SHORT", "OPEN")).toBe("down");
    expect(tradeMarkerTone("SHORT", "CLOSE")).toBe("flat");
    expect(tradeMarkerTone("LONG", "CLOSE_TODAY")).toBe("flat");
    expect(tradeMarkerTone("ROLL", "ROLL")).toBe("roll");
  });
});

describe("buildTradeMarkers", () => {
  it("只保留当前品种，按成交时间排序并对齐当前周期", () => {
    const markers = buildTradeMarkers(BARS, [
      {
        id: 2,
        ts: "2026-11-10T09:01:20",
        price: "3005",
        symbol: "rb",
        contract: "rb2701",
        direction: "SHORT",
        offset: "CLOSE",
        pnl: "120",
      },
      {
        id: 1,
        ts: "2026-11-10T09:00:10",
        price: "3000",
        symbol: "rb",
        contract: "rb2701",
        direction: "LONG",
        offset: "OPEN",
        pnl: null,
      },
      {
        id: 3,
        ts: "2026-11-10T09:01:20",
        price: "3005",
        symbol: "cu",
        contract: "cu2701",
        direction: "LONG",
        offset: "OPEN",
      },
      {
        id: 4,
        ts: "2026-11-01T09:00:00",
        price: "2900",
        symbol: "rb",
        contract: "rb2701",
        direction: "LONG",
        offset: "OPEN",
      },
    ], "rb");

    expect(markers.map((m) => m.trade_pk)).toEqual([1, 2]);
    expect(markers[0]).toMatchObject({
      ts: "2026-11-10T09:00:00",
      label: "买",
      contract: "rb2701",
    });
    expect(markers[1]).toMatchObject({
      ts: "2026-11-10T09:01:00",
      label: "平多",
      pnl: "120",
    });
  });

  it("无价格/无时间的脏数据被丢弃", () => {
    const markers = buildTradeMarkers(BARS, [
      { id: 9, ts: "2026-11-10T09:01:00", price: "", symbol: "rb" },
    ], "rb");
    expect(markers).toHaveLength(0);
  });
});
