/** 前端单测（P1）：下单纯函数（价型解析/可平量/校验/格式化）。 */

import { describe, expect, it } from "vitest";
import type { QuoteSnapshot } from "../src/api/market";
import {
  buildOrderPayload,
  changeClass,
  closeableOf,
  fmt,
  fmtPct,
  heldContractsOf,
  resolveCloseSide,
  resolveOpponentPrice,
  topOfBook,
  trendTone,
  validateOrder,
} from "../src/lib/order";
import { boll, ema, kdj, last, macd, rsi, sma } from "../src/lib/indicators";

const QUOTE: QuoteSnapshot = {
  symbol: "rb",
  ts: "2026-10-21T06:00:00",
  last: "3081",
  prev_close: "3067",
  change_pct: 0.46,
  bid1: "3080",
  ask1: "3081",
  bids: [["3080", "50"]],
  asks: [["3081", "20"]],
  live: true,
};

describe("trendTone 分时涨跌色（F-44）", () => {
  it("高于昨收 → up；低于昨收 → down", () => {
    expect(trendTone(3001, 3000)).toBe("up");
    expect(trendTone(2999, 3000)).toBe("down");
  });

  it("平盘 → flat（不得判红）", () => {
    expect(trendTone(3000, 3000)).toBe("flat");
  });

  it("昨收缺失/非法 → flat（不得猜方向）", () => {
    expect(trendTone(3000, null)).toBe("flat");
    expect(trendTone(3000, undefined)).toBe("flat");
    expect(trendTone(null, 3000)).toBe("flat");
  });
});

describe("order 价型解析", () => {
  it("topOfBook 取买卖一", () => {
    expect(topOfBook(QUOTE)).toEqual({ bid: 3080, ask: 3081 });
    expect(topOfBook(null)).toEqual({ bid: null, ask: null });
  });

  it("topOfBook 标量缺失时取同源盘口首档（不拿 last 伪造买一/卖一）", () => {
    const quote = {
      ...QUOTE,
      bid1: null,
      ask1: null,
      bids: [["3031", "12"]] as [string, string][],
      asks: [["3033", "8"]] as [string, string][],
    };
    expect(topOfBook(quote)).toEqual({ bid: 3031, ask: 3033 });
  });

  it("对手价：买→卖一，卖→买一", () => {
    expect(resolveOpponentPrice(QUOTE, true)).toBe(3081);
    expect(resolveOpponentPrice(QUOTE, false)).toBe(3080);
  });

  it("最新价单取 last（payload 挂限价）", () => {
    const payload = buildOrderPayload({
      contract: "rb2701",
      action: "OPEN_LONG",
      priceType: "LAST",
      quote: QUOTE,
      manualPrice: null,
      quantity: 1,
    });
    expect(payload.limit_price).toBe("3081");
  });
});

describe("buildOrderPayload", () => {
  it("买开 + 对价 → LONG/OPEN/LIMIT@卖一", () => {
    const payload = buildOrderPayload({
      contract: "rb2701",
      action: "OPEN_LONG",
      priceType: "OPPONENT",
      quote: QUOTE,
      manualPrice: null,
      quantity: 2,
    });
    expect(payload).toEqual({
      contract: "rb2701",
      direction: "LONG",
      offset: "OPEN",
      quantity: 2,
      price_type: "LIMIT",
      limit_price: "3081",
    });
  });

  it("卖开 + 对价 → SHORT/OPEN/LIMIT@买一", () => {
    const payload = buildOrderPayload({
      contract: "rb2701",
      action: "OPEN_SHORT",
      priceType: "OPPONENT",
      quote: QUOTE,
      manualPrice: null,
      quantity: 1,
    });
    expect(payload.direction).toBe("SHORT");
    expect(payload.limit_price).toBe("3080");
  });

  it("平多 → SHORT/CLOSE（卖出报单，后端自动拆分）", () => {
    const payload = buildOrderPayload({
      contract: "rb2701",
      action: "CLOSE_LONG",
      priceType: "MARKET",
      quote: QUOTE,
      manualPrice: null,
      quantity: 3,
    });
    expect(payload.direction).toBe("SHORT");
    expect(payload.offset).toBe("CLOSE");
    expect(payload.price_type).toBe("MARKET");
    expect(payload.limit_price).toBeNull();
  });

  it("平空 → LONG/CLOSE（买入报单）", () => {
    const payload = buildOrderPayload({
      contract: "rb2701",
      action: "CLOSE_SHORT",
      priceType: "MARKET",
      quote: QUOTE,
      manualPrice: null,
      quantity: 2,
    });
    expect(payload.direction).toBe("LONG");
    expect(payload.offset).toBe("CLOSE");
    expect(payload.quantity).toBe(2);
  });

  it("平仓对价按报单方向取价：平多取买一，平空取卖一", () => {
    const closeLong = buildOrderPayload({
      contract: "rb2701",
      action: "CLOSE_LONG",
      priceType: "OPPONENT",
      quote: QUOTE,
      manualPrice: null,
      quantity: 1,
    });
    const closeShort = buildOrderPayload({
      contract: "rb2701",
      action: "CLOSE_SHORT",
      priceType: "OPPONENT",
      quote: QUOTE,
      manualPrice: null,
      quantity: 1,
    });
    expect(closeLong.limit_price).toBe("3080");
    expect(closeShort.limit_price).toBe("3081");
  });

  it("平仓不携带开仓保护价；下单请求不含已下线的移动止损字段", () => {
    const payload = buildOrderPayload({
      contract: "rb2701",
      action: "CLOSE_LONG",
      priceType: "MARKET",
      quote: QUOTE,
      manualPrice: null,
      quantity: 1,
      stopLossPrice: 3000,
      takeProfitPrice: 3200,
    });
    expect(payload.stop_loss_price).toBeUndefined();
    expect(payload.take_profit_price).toBeUndefined();
    // S-06：移动止损已下线，payload 类型与运行时都不得再出现 trailing 字段。
    expect(payload).not.toHaveProperty("trailing_mode");
    expect(payload).not.toHaveProperty("trail_distance");
  });

  it("挂价取手输价", () => {
    const payload = buildOrderPayload({
      contract: "rb2701",
      action: "OPEN_LONG",
      priceType: "LIMIT",
      quote: QUOTE,
      manualPrice: 3050,
      quantity: 1,
    });
    expect(payload.limit_price).toBe("3050");
  });
});

describe("可平量与校验", () => {
  const positions = [
    { contract: "rb2701", direction: "LONG", quantity: "3" },
    { contract: "rb2701", direction: "SHORT", quantity: "1" },
    { contract: "hc2701", direction: "LONG", quantity: "2" },
  ];

  it("按合约聚合可平量", () => {
    expect(closeableOf(positions, "rb2701")).toEqual({ long: 3, short: 1 });
    expect(closeableOf(positions, "hc2701")).toEqual({ long: 2, short: 0 });
    expect(closeableOf(positions, "i2701")).toEqual({ long: 0, short: 0 });
  });

  it("平仓超量不再由前端拦截（W3-05 以后端柜台快照为准）", () => {
    const error = validateOrder({
      action: "CLOSE_LONG",
      quantity: 5,
      priceType: "MARKET",
      manualPrice: null,
      quote: QUOTE,
      positions,
      contract: "rb2701",
    });
    expect(error).toBeNull();
  });

  it("本地投影为 0 时也不拦截平仓（后端快照可能仍有仓）", () => {
    const error = validateOrder({
      action: "CLOSE_LONG",
      quantity: 1,
      priceType: "MARKET",
      manualPrice: null,
      quote: QUOTE,
      positions,
      contract: "i2701",
    });
    expect(error).toBeNull();
  });

  it("挂价未填价被拒", () => {
    const error = validateOrder({
      action: "OPEN_LONG",
      quantity: 1,
      priceType: "LIMIT",
      manualPrice: null,
      quote: QUOTE,
      positions,
      contract: "rb2701",
    });
    expect(error).toBe("挂价必须指定有效价格");
  });

  it("数量非正被拒", () => {
    expect(
      validateOrder({ action: "OPEN_LONG", quantity: 0, priceType: "MARKET", manualPrice: null, quote: QUOTE, positions, contract: "rb2701" }),
    ).toBe("数量必须为正整数");
  });

  it("合法开仓通过", () => {
    expect(
      validateOrder({ action: "OPEN_LONG", quantity: 1, priceType: "OPPONENT", manualPrice: null, quote: QUOTE, positions, contract: "rb2701" }),
    ).toBeNull();
  });
});

describe("resolveCloseSide 平仓方向解析（三键）", () => {
  const positions = [
    { contract: "rb2701", direction: "LONG", quantity: "3" },
    { contract: "rb2610", direction: "SHORT", quantity: "2" },
    { contract: "rb2609", direction: "LONG", quantity: "1" },
    { contract: "rb2609", direction: "SHORT", quantity: "1" },
  ];

  it("仅多单 → side=LONG", () => {
    expect(resolveCloseSide(positions, "rb2701")).toEqual({
      side: "LONG",
      long: 3,
      short: 0,
    });
  });

  it("仅空单 → side=SHORT", () => {
    expect(resolveCloseSide(positions, "rb2610")).toEqual({
      side: "SHORT",
      long: 0,
      short: 2,
    });
  });

  it("多空双边 → 无法自动定向，reason=AMBIGUOUS", () => {
    expect(resolveCloseSide(positions, "rb2609")).toEqual({
      side: null,
      long: 1,
      short: 1,
      reason: "AMBIGUOUS",
    });
  });

  it("无仓 → side=null, reason=NONE", () => {
    expect(resolveCloseSide(positions, "i2701")).toEqual({
      side: null,
      long: 0,
      short: 0,
      reason: "NONE",
    });
    expect(resolveCloseSide([], "rb2701")).toEqual({
      side: null,
      long: 0,
      short: 0,
      reason: "NONE",
    });
  });

  it("多合约独立解析：其他合约的持仓不影响当前合约方向", () => {
    expect(resolveCloseSide(positions, "rb2701").side).toBe("LONG");
    expect(resolveCloseSide(positions, "rb2610").side).toBe("SHORT");
  });

  it("数量为 0 的持仓不参与解析", () => {
    expect(
      resolveCloseSide([{ contract: "rb2701", direction: "SHORT", quantity: "0" }], "rb2701"),
    ).toEqual({ side: null, long: 0, short: 0, reason: "NONE" });
  });
});

describe("格式化（红涨绿跌）", () => {
  it("fmt 千分位", () => {
    expect(fmt(1234567.891)).toBe("1,234,567.89");
    expect(fmt(null)).toBe("--");
    expect(fmt(5, 0)).toBe("5");
  });

  it("fmtPct 带符号", () => {
    expect(fmtPct(0.46)).toBe("+0.46%");
    expect(fmtPct(-1.2)).toBe("-1.20%");
    expect(fmtPct(null)).toBe("--");
  });

  it("changeClass", () => {
    expect(changeClass(1)).toBe("text-up");
    expect(changeClass(-1)).toBe("text-down");
    expect(changeClass(0)).toBe("text-flat");
  });
});

describe("指标计算", () => {
  const values = Array.from({ length: 40 }, (_, i) => 100 + Math.sin(i / 3) * 5);

  it("SMA 长度与末值", () => {
    const out = sma([1, 2, 3, 4, 5], 3);
    expect(out).toEqual([NaN, NaN, 2, 3, 4]);
  });

  it("EMA 首值=首元素", () => {
    const out = ema([10, 20, 30], 3);
    expect(out[0]).toBe(10);
    expect(out[out.length - 1]).toBeGreaterThan(10);
  });

  it("BOLL 中轨=SMA，上下轨包裹", () => {
    const b = boll(values, 20, 2);
    const mid = last(b.mid);
    const up = last(b.up);
    const low = last(b.low);
    expect(mid).not.toBeNull();
    expect(up!).toBeGreaterThan(mid!);
    expect(low!).toBeLessThan(mid!);
  });

  it("MACD 三线同长", () => {
    const m = macd(values);
    expect(m.dif).toHaveLength(values.length);
    expect(m.dea).toHaveLength(values.length);
    expect(m.bar).toHaveLength(values.length);
  });

  it("KDJ 范围合理", () => {
    const highs = values.map((v) => v + 1);
    const lows = values.map((v) => v - 1);
    const k = kdj(highs, lows, values);
    expect(k.k).toHaveLength(values.length);
    for (const v of k.k) {
      expect(v).toBeGreaterThanOrEqual(0);
      expect(v).toBeLessThanOrEqual(100);
    }
  });

  it("RSI 0-100", () => {
    const out = rsi(values, 6);
    for (const v of out) {
      if (Number.isNaN(v)) continue;
      expect(v).toBeGreaterThanOrEqual(0);
      expect(v).toBeLessThanOrEqual(100);
    }
  });
});

describe("持仓合约解析（F-03）", () => {
  const positions = [
    { contract: "rb2610", symbol: "rb", direction: "LONG", quantity: "2" },
    { contract: "rb2701", symbol: "rb", direction: "LONG", quantity: "3" },
    { contract: "rb2701", symbol: "rb", direction: "SHORT", quantity: "1" },
    { contract: "hc2701", symbol: "hc", direction: "LONG", quantity: "5" },
    { contract: "rb2609", symbol: "rb", direction: "LONG", quantity: "0" },
  ];

  it("只取当前品种数量>0 的合约，按总持仓量降序去重", () => {
    expect(heldContractsOf(positions, "rb")).toEqual(["rb2701", "rb2610"]);
    expect(heldContractsOf(positions, "hc")).toEqual(["hc2701"]);
  });

  it("无持仓返回空数组（不猜测行情主力合约）", () => {
    expect(heldContractsOf(positions, "i")).toEqual([]);
    expect(heldContractsOf([], "rb")).toEqual([]);
  });

  it("symbol 缺失时按合约代码推导，带交易所前缀也能识别", () => {
    expect(
      heldContractsOf(
        [
          { contract: "SHFE.rb2610", quantity: "2" },
          { contract: "rb2701", quantity: "1" },
        ],
        "rb",
      ),
    ).toEqual(["SHFE.rb2610", "rb2701"]);
  });
});
