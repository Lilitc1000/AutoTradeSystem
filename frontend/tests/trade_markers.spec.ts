/** S-07 成交标记纯函数：当前周期对齐、买卖/平多平空标签与颜色、品种过滤。 */

import { describe, expect, it } from "vitest";
import {
  alignTradeTsToBar,
  buildRollMarkers,
  buildTradeMarkers,
  locateTradeBar,
  markerSignature,
  tradeMarkerLabel,
  tradeMarkerTone,
} from "../src/lib/trade_markers";

const BARS = [{ ts: "2026-11-10T09:00:00" }, { ts: "2026-11-10T09:01:00" }, { ts: "2026-11-10T09:02:00" }];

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
    const markers = buildTradeMarkers(
      BARS,
      [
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
      ],
      "rb",
    );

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
    const markers = buildTradeMarkers(BARS, [{ id: 9, ts: "2026-11-10T09:01:00", price: "", symbol: "rb" }], "rb");
    expect(markers).toHaveLength(0);
  });
});

describe("buildTradeMarkers 聚合（仅工作台抽屉启用）", () => {
  const trades = [
    {
      id: 1,
      ts: "2026-11-10T09:01:05",
      price: "3000",
      symbol: "rb",
      contract: "rb2701",
      direction: "LONG",
      offset: "OPEN",
    },
    {
      id: 2,
      ts: "2026-11-10T09:01:20",
      price: "3001",
      symbol: "rb",
      contract: "rb2701",
      direction: "LONG",
      offset: "OPEN",
    },
    {
      id: 3,
      ts: "2026-11-10T09:01:40",
      price: "3002",
      symbol: "rb",
      contract: "rb2701",
      direction: "SHORT",
      offset: "CLOSE",
    },
    {
      id: 4,
      ts: "2026-11-10T09:02:05",
      price: "3010",
      symbol: "rb",
      contract: "rb2701",
      direction: "LONG",
      offset: "OPEN",
    },
    {
      id: 5,
      ts: "2026-11-10T09:02:10",
      price: "9999",
      symbol: "rb",
      contract: "rb2702",
      direction: "LONG",
      offset: "OPEN",
    },
  ];

  it("同 (contract, bar_ts) 多成交合并为一个标记，显示笔数与首笔方向", () => {
    const markers = buildTradeMarkers(BARS, trades, "rb", { aggregate: true });
    expect(markers).toHaveLength(3);
    expect(markers[0]).toMatchObject({
      ts: "2026-11-10T09:01:00",
      contract: "rb2701",
      count: 3,
      trade_pks: [1, 2, 3],
      trade_pk: 1,
      label: "买×3",
    });
    expect(markers[1]).toMatchObject({
      ts: "2026-11-10T09:02:00",
      contract: "rb2701",
      count: 1,
      label: "买",
    });
    expect(markers[0].marker_key).toBe("agg:rb2701|2026-11-10T09:01:00");
  });

  it("不同合约即使同一 bar 也不合并，聚合盈亏不伪造", () => {
    const markers = buildTradeMarkers(BARS, trades, "rb", { aggregate: true });
    // 不同合约不合并（仍各自成标记）；聚合标记不展示单笔盈亏。
    expect(markers.map((m) => m.contract)).toEqual(["rb2701", "rb2701", "rb2702"]);
    expect(markers[0].count).toBe(3);
    expect(markers[0].pnl).toBeNull();
    expect(markers[2].contract).toBe("rb2702");
    expect(markers[2].count).toBe(1);
  });

  it("默认关闭：仍逐笔标记（SymbolView/回测行为不变）", () => {
    const markers = buildTradeMarkers(BARS, trades, "rb");
    expect(markers.map((m) => m.trade_pk)).toEqual([1, 2, 3, 4, 5]);
    expect(markers.every((m) => m.count === undefined)).toBe(true);
  });
});

describe("buildRollMarkers（B-5 换月标记）", () => {
  it("事件时间对齐到不晚于事件的最后一根 bar，早于首根不画", () => {
    const markers = buildRollMarkers(BARS, [
      {
        ts: "2026-11-10T09:01:30",
        old_contract: "rb2701",
        new_contract: "rb2705",
        old_price: 3000,
        new_price: 3020,
      },
      {
        ts: "2026-11-10T08:59:59",
        old_contract: "rb2701",
        new_contract: "rb2705",
        old_price: 3000,
        new_price: 3020,
      },
    ]);

    expect(markers).toHaveLength(1);
    expect(markers[0]).toMatchObject({
      ts: "2026-11-10T09:01:00",
      price: 3020,
      label: "换月 rb2701→rb2705",
      side: "ROLL",
      offset: "ROLL",
      contract: "rb2705",
    });
    // 换月标记走 roll tone，且不带 trade_pk（不可点击）
    expect(tradeMarkerTone(markers[0].side, markers[0].offset)).toBe("roll");
    expect(markers[0]).not.toHaveProperty("trade_pk");
  });

  it("多事件按 bar 时间排序；新价缺失回退旧价，两边都缺失则跳过", () => {
    const markers = buildRollMarkers(BARS, [
      {
        ts: "2026-11-10T09:02:10",
        old_contract: "rb2701",
        new_contract: "rb2709",
        old_price: 3010,
        new_price: null,
      },
      {
        ts: "2026-11-10T09:00:05",
        old_contract: "rb2612",
        new_contract: "rb2701",
        old_price: 2990,
        new_price: 3000,
      },
      {
        ts: "2026-11-10T09:01:10",
        old_contract: "rb2705",
        new_contract: "rb2709",
        old_price: null,
        new_price: null,
      },
    ]);

    expect(markers.map((m) => m.ts)).toEqual(["2026-11-10T09:00:00", "2026-11-10T09:02:00"]);
    expect(markers[0]).toMatchObject({ price: 3000, label: "换月 rb2612→rb2701" });
    // new_price 缺失时用 old_price 定位，仍保留换月文案
    expect(markers[1]).toMatchObject({ price: 3010, label: "换月 rb2701→rb2709" });
  });

  it("空 bars / 空事件返回空数组", () => {
    expect(
      buildRollMarkers(
        [],
        [
          {
            ts: "2026-11-10T09:01:00",
            old_contract: "rb2701",
            new_contract: "rb2705",
            old_price: 1,
            new_price: 2,
          },
        ],
      ),
    ).toEqual([]);
    expect(buildRollMarkers(BARS, [])).toEqual([]);
  });
});

describe("markerSignature（聚合成交主键集合）", () => {
  const base = {
    ts: "2026-11-10T09:01:00",
    price: 3000,
    side: "LONG",
    offset: "OPEN",
    label: "买×2",
    trade_pk: 1,
    count: 2,
    marker_key: "agg:rb2701|2026-11-10T09:01:00",
    pnl: null,
    contract: "rb2701",
    reason: "开仓",
  };

  it("同 bar/同笔数但成交集合变化时签名不同（热区必须重建）", () => {
    const a = markerSignature([{ ...base, trade_pks: [1, 2] }]);
    const b = markerSignature([{ ...base, trade_pks: [1, 3] }]);
    expect(a).not.toBe(b);
  });

  it("成交主键顺序不影响签名（排序后 join）", () => {
    const a = markerSignature([{ ...base, trade_pks: [2, 1] }]);
    const b = markerSignature([{ ...base, trade_pks: [1, 2] }]);
    expect(a).toBe(b);
  });

  it("无 trade_pks 的逐笔标记签名保持稳定", () => {
    const marker = { ...base, count: undefined, marker_key: undefined, trade_pks: undefined };
    expect(markerSignature([marker])).toBe(markerSignature([{ ...marker }]));
  });
});
