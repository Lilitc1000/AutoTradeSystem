/** 行情数值解析与展示口径（S-02/F-71/F80-C2）：不混源、基准只认昨结算。 */
import { describe, expect, it } from "vitest";
import {
  liveOpenBlockedReason,
  mergeTickQuote,
  num,
  quoteAgeSeconds,
  quoteBase,
  quoteChangePct,
  quoteDisplayLast,
  quoteDisplayQuality,
  quoteIsExecutable,
  quoteLast,
  quotePriceVisible,
  quoteReasonText,
  quoteSourceBadge,
} from "../src/lib/quote";
import type { QuoteSnapshot } from "../src/api/market";

const NOW = Date.parse("2026-11-13T10:00:00");

function quote(overrides: Partial<QuoteSnapshot> = {}): QuoteSnapshot {
  return {
    symbol: "rb",
    contract: "rb2701",
    ts: "2026-11-13T09:59:50",
    last: "3032",
    pre_settlement: "3031",
    change_pct: 0.03,
    source: "ctp",
    quality: "executable",
    environment: "LIVE",
    bids: [["3031", "12"]],
    asks: [["3033", "8"]],
    depth_levels: 1,
    live: true,
    ...overrides,
  };
}

describe("num", () => {
  it("解析字符串/数字，空值与非法值返回 null", () => {
    expect(num("12678")).toBe(12678);
    expect(num(0)).toBe(0);
    expect(num("")).toBeNull();
    expect(num(null)).toBeNull();
    expect(num(undefined)).toBeNull();
    expect(num("abc")).toBeNull();
  });
});

describe("涨跌基准（INV-80-7）", () => {
  it("只认同源昨结算，缺失/0 一律 null（不回退昨收/昨结）", () => {
    expect(quoteBase({ pre_settlement: "12610" })).toBe(12610);
    expect(quoteBase({ prev_close: "12632", pre_close: "12600" })).toBeNull();
    expect(quoteBase({ pre_settlement: "0", prev_close: "12632" })).toBeNull();
    expect(quoteBase({})).toBeNull();
    expect(quoteBase(null)).toBeNull();
  });
});

describe("涨跌幅", () => {
  it("可执行快照：后端已给 change_pct 时直接使用", () => {
    expect(quoteChangePct(quote(), NOW)).toBe(0.03);
  });

  it("tick payload 缺 change_pct 时用同源 last/昨结算补算（保留两位小数）", () => {
    expect(quoteChangePct({ last: "3032", pre_settlement: "3031", source: "ctp" }, NOW)).toBe(0.03);
    expect(
      quoteChangePct(
        { last: "12632", pre_settlement: "12610", source: "tq", quality: "sim_executable", environment: "SIM" },
        NOW,
      ),
    ).toBe(0.17);
  });

  it("无最新价或基准缺失返回 null（页面显示 --，不猜测）", () => {
    expect(quoteChangePct(quote({ last: null }), NOW)).toBeNull();
    expect(quoteChangePct(quote({ pre_settlement: null, change_pct: 0.5 }), NOW)).toBeNull();
    expect(quoteChangePct(null, NOW)).toBeNull();
  });

  it("基准来源与行情源不同源 → 不可算", () => {
    expect(
      quoteChangePct(quote({ change_base_source: "tq", source: "ctp" }), NOW),
    ).toBeNull();
  });

  it("不可用/过期快照不显示涨跌幅；研究快照可展示但不可执行", () => {
    expect(quoteChangePct(quote({ quality: "unavailable" }), NOW)).toBeNull();
    expect(quoteChangePct(quote({ quality: "stale" }), NOW)).toBeNull();
    // research_only 是有效快照（无 active 账号时仅展示），徽标标注「TQ 研究」
    expect(quoteChangePct(quote({ quality: "research_only" }), NOW)).toBe(0.03);
  });

  it("无 quality 的静态日线回落（无 source）不显示涨跌幅", () => {
    expect(
      quoteChangePct({ last: 3000, prev_close: 2990, change_pct: 0.33 }, NOW),
    ).toBeNull();
  });
});

describe("展示质量与时效", () => {
  it("可执行快照超过 60s 降级为延迟展示，超过 600s 为过期", () => {
    expect(quoteDisplayQuality(quote({ ts: "2026-11-13T09:58:00" }), NOW)).toBe("display_only");
    expect(quoteDisplayQuality(quote({ ts: "2026-11-13T09:40:00" }), NOW)).toBe("stale");
    expect(quoteDisplayQuality(quote(), NOW)).toBe("executable");
  });

  it("不可用/研究质量不因时间新鲜而升级", () => {
    expect(quoteDisplayQuality(quote({ quality: "unavailable" }), NOW)).toBe("unavailable");
    expect(quoteDisplayQuality(quote({ quality: "research_only" }), NOW)).toBe("research_only");
  });

  it("quoteAgeSeconds：ts 缺失/非法返回 null", () => {
    expect(quoteAgeSeconds({ ts: "2026-11-13T09:59:50" }, NOW)).toBe(10);
    expect(quoteAgeSeconds({ ts: null }, NOW)).toBeNull();
    expect(quoteAgeSeconds({ ts: "not-a-time" }, NOW)).toBeNull();
  });
});

describe("价格展示", () => {
  it("可执行/延迟/过期可展示价格；研究仅展示；不可用不展示", () => {
    expect(quoteDisplayLast(quote(), NOW)).toBe(3032);
    expect(quoteDisplayLast(quote({ quality: "display_only" }), NOW)).toBe(3032);
    expect(quoteDisplayLast(quote({ quality: "stale" }), NOW)).toBe(3032);
    expect(quoteDisplayLast(quote({ quality: "research_only" }), NOW)).toBe(3032);
    expect(quoteDisplayLast(quote({ quality: "unavailable" }), NOW)).toBeNull();
  });

  it("无 quality 时必须带 source（SSE tick）才展示；日线静态回落不展示", () => {
    expect(quotePriceVisible({ last: "3032", source: "ctp" }, NOW)).toBe(true);
    expect(quotePriceVisible({ last: 3000, prev_close: 2990 }, NOW)).toBe(false);
    expect(quoteDisplayLast({ last: 3000, prev_close: 2990 }, NOW)).toBeNull();
  });

  it("quoteLast 保留原始解析（不判断来源，供下单价格计算）", () => {
    expect(quoteLast({ last: "12678" })).toBe(12678);
    expect(quoteLast({ last: "" })).toBeNull();
    expect(quoteLast(null)).toBeNull();
  });
});

describe("来源徽标", () => {
  it("LIVE CTP → CTP 实盘；SIM TQ → TQ 仿真；研究 → TQ 研究", () => {
    // CTP 实盘主报价用 primary（蓝），不得与「行情不可用」的 error（红）同色。
    expect(quoteSourceBadge(quote(), NOW)).toEqual({ label: "CTP 实盘", type: "primary" });
    expect(
      quoteSourceBadge(
        quote({ source: "tq", quality: "sim_executable", environment: "SIM" }),
        NOW,
      ),
    ).toEqual({ label: "TQ 仿真", type: "success" });
    expect(quoteSourceBadge(quote({ quality: "research_only" }), NOW)).toEqual({
      label: "TQ 研究",
      type: "info",
    });
    expect(quoteSourceBadge(quote({ quality: "unavailable" }), NOW)).toEqual({
      label: "行情不可用",
      type: "error",
    });
    expect(quoteSourceBadge(quote({ quality: "stale" }), NOW)).toEqual({
      label: "已过期",
      type: "warning",
    });
    expect(quoteSourceBadge(null, NOW)).toEqual({ label: "行情不可用", type: "error" });
  });

  it("SIM 整体切 CTP 时显示 CTP 仿真（源必须真实反映）", () => {
    expect(
      quoteSourceBadge(
        quote({ source: "ctp", quality: "sim_executable", environment: "SIM" }),
        NOW,
      ),
    ).toEqual({ label: "CTP 仿真", type: "success" });
  });
});

describe("原因码文案", () => {
  it("已知原因码 → 中文；未知/空 → null", () => {
    expect(quoteReasonText("CTP_NO_TICK")).toBe("CTP 无行情推送");
    expect(quoteReasonText("NO_ACTIVE_ACCOUNT")).toBe("未激活交易账号");
    expect(quoteReasonText("PRE_SETTLEMENT_MISSING")).toContain("昨结算");
    expect(quoteReasonText(null)).toBeNull();
    expect(quoteReasonText("SOMETHING_NEW" as never)).toBeNull();
  });
});

describe("LIVE 开仓入口阻断", () => {
  it("LIVE + 不可执行 → 阻断并带原因", () => {
    const reason = liveOpenBlockedReason(
      quote({ quality: "unavailable", quote_unavailable_reason: "CTP_NO_TICK" }),
      null,
      NOW,
    );
    expect(reason).toContain("CTP 无行情推送");
    expect(reason).toContain("平仓需实时柜台校验");
  });

  it("LIVE + executable 放行；display_only 阻断", () => {
    expect(liveOpenBlockedReason(quote(), null, NOW)).toBeNull();
    expect(
      liveOpenBlockedReason(quote({ quality: "display_only" }), null, NOW),
    ).toContain("未达可执行时效");
  });

  it("SIM/无环境不阻断（后端 fail-closed 兜底）", () => {
    expect(
      liveOpenBlockedReason(quote({ quality: "unavailable", environment: "SIM" }), "SIM", NOW),
    ).toBeNull();
    expect(liveOpenBlockedReason(null, null, NOW)).toBeNull();
  });

  it("quality 缺失（旧协议/SSE tick）不猜，交后端拒绝", () => {
    expect(
      liveOpenBlockedReason({ last: "3032", source: "ctp", environment: "LIVE" }, null, NOW),
    ).toBeNull();
  });

  it("environment 缺失时用账号环境兜底", () => {
    expect(
      liveOpenBlockedReason(
        quote({ environment: null, quality: "unavailable" }),
        "LIVE",
        NOW,
      ),
    ).not.toBeNull();
  });
});

describe("SSE tick 合并（不混源）", () => {
  it("同源 tick 允许续接缺失字段并保留 quality", () => {
    const prev = quote({ pre_settlement: "3031", quality: "executable" });
    const tick = { symbol: "rb", ts: "2026-11-13T09:59:55", last: "3035", source: "ctp", live: true } as QuoteSnapshot;
    const { quote: merged, accept } = mergeTickQuote(prev, tick);
    expect(accept).toBe(true);
    expect(merged.last).toBe("3035");
    expect(merged.pre_settlement).toBe("3031");
    expect(merged.quality).toBe("executable");
  });

  it("LIVE 下 TQ tick 不得覆盖 CTP 主报价（直接拒绝，不整块切换）", () => {
    const prev = quote();
    const tick = {
      symbol: "rb",
      ts: "2026-11-13T09:59:55",
      last: "9999",
      source: "tq",
      quality: "sim_executable",
      environment: "LIVE",
      live: true,
    } as QuoteSnapshot;
    const { quote: merged, accept } = mergeTickQuote(prev, tick);
    // INV-80-5：LIVE 主报价只能是 CTP；TQ 是研究参考，不得覆盖价格/基准/盘口
    expect(accept).toBe(false);
    expect(merged).toBe(prev);
    expect(merged.source).toBe("ctp");
    expect(merged.last).toBe("3032");
    expect(merged.pre_settlement).toBe("3031");
  });

  it("SIM 下 CTP↔TQ 跨源整块切换（不跨源续接基准/盘口）", () => {
    const prev = quote({ source: "ctp", environment: "SIM", quality: "sim_executable" });
    const tick = {
      symbol: "rb",
      ts: "2026-11-13T09:59:55",
      last: "9999",
      source: "tq",
      quality: "sim_executable",
      environment: "SIM",
      live: true,
    } as QuoteSnapshot;
    const { quote: merged, accept } = mergeTickQuote(prev, tick);
    expect(accept).toBe(true);
    expect(merged.source).toBe("tq");
    expect(merged.last).toBe("9999");
    expect(merged.pre_settlement).toBeNull();
    expect(merged.bids).toBeUndefined();
  });

  it("tick 无 source 且已有带 source 快照 → 丢弃（不猜来源）", () => {
    const prev = quote();
    const tick = { symbol: "rb", ts: "2026-11-13T09:59:55", last: "1", live: true } as QuoteSnapshot;
    const { quote: merged, accept } = mergeTickQuote(prev, tick);
    expect(accept).toBe(false);
    expect(merged).toBe(prev);
  });

  it("无历史快照时接受首个 tick（向后兼容旧 payload）", () => {
    const tick = { symbol: "rb", ts: "2026-11-13T09:59:55", last: "3035", source: "tq", live: true } as QuoteSnapshot;
    const { quote: merged, accept } = mergeTickQuote(null, tick);
    expect(accept).toBe(true);
    expect(merged.last).toBe("3035");
  });

  it("LIVE 下即使 prev 为空也拒绝 TQ 主报价（tick 自带环境）", () => {
    const tick = {
      symbol: "rb",
      ts: "2026-11-13T09:59:55",
      last: "9999",
      source: "tq",
      quality: "research_only",
      environment: "LIVE",
      live: true,
    } as QuoteSnapshot;
    const { quote: merged, accept } = mergeTickQuote(null, tick);
    expect(accept).toBe(false);
    // 调用方必须忽略 rejected 的 quote；这里保留 tick 只为返回值非空。
    expect(merged.last).toBe("9999");
  });

  it("LIVE 下即使 prev 为空也拒绝 TQ 主报价（当前账号环境入参）", () => {
    const tick = {
      symbol: "rb",
      ts: "2026-11-13T09:59:55",
      last: "9999",
      source: "tq",
      quality: "research_only",
      live: true,
    } as QuoteSnapshot;
    const { accept } = mergeTickQuote(null, tick, { environment: "LIVE", accountId: 1 });
    expect(accept).toBe(false);
  });

  it("tick 属于其他账号 → 拒绝，不得覆盖当前账号快照", () => {
    const prev = quote({ account_id: 1 });
    const tick = {
      symbol: "rb",
      ts: "2026-11-13T09:59:55",
      last: "9999",
      source: "ctp",
      account_id: 2,
      live: true,
    } as QuoteSnapshot;
    const { quote: merged, accept } = mergeTickQuote(prev, tick, {
      environment: "LIVE",
      accountId: 1,
    });
    expect(accept).toBe(false);
    expect(merged).toBe(prev);
    expect(merged.last).toBe("3032");
  });

  it("同账号 tick 正常接受（账号上下文一致）", () => {
    const prev = quote({ account_id: 1 });
    const tick = {
      symbol: "rb",
      ts: "2026-11-13T09:59:55",
      last: "3036",
      source: "ctp",
      account_id: 1,
      live: true,
    } as QuoteSnapshot;
    const { quote: merged, accept } = mergeTickQuote(prev, tick, {
      environment: "LIVE",
      accountId: 1,
    });
    expect(accept).toBe(true);
    expect(merged.last).toBe("3036");
    expect(merged.pre_settlement).toBe("3031");
  });
});

describe("SSE tick 不得升级已锁定的质量", () => {
  const tickWithoutQuality = {
    symbol: "rb",
    ts: "2026-11-13T09:59:55",
    last: "3035",
    source: "ctp",
    live: true,
  } as QuoteSnapshot;

  const tickExecutable = {
    ...tickWithoutQuality,
    quality: "executable",
  } as QuoteSnapshot;

  it("unavailable 快照：同源 tick 无 quality 或带 executable 都保持不可见", () => {
    const prev = quote({ quality: "unavailable", last: null });
    for (const tick of [tickWithoutQuality, tickExecutable]) {
      const { quote: merged } = mergeTickQuote(prev, tick);
      expect(merged.quality).toBe("unavailable");
      expect(quoteDisplayLast(merged, NOW)).toBeNull();
      expect(quoteSourceBadge(merged, NOW).label).toBe("行情不可用");
    }
  });

  it("stale 快照：tick 带 executable 不得回到实时", () => {
    const prev = quote({ quality: "stale" });
    const { quote: merged } = mergeTickQuote(prev, tickExecutable);
    expect(merged.quality).toBe("stale");
    expect(quoteDisplayQuality(merged, NOW)).toBe("stale");
    expect(quoteSourceBadge(merged, NOW).label).toBe("已过期");
  });

  it("research_only 快照：tick 带 executable 不得升级为可执行主报价", () => {
    const prev = quote({ quality: "research_only", source: "tq", environment: "SIM" });
    const { quote: merged } = mergeTickQuote(
      prev,
      { ...tickExecutable, source: "tq", quality: "sim_executable" } as QuoteSnapshot,
      { environment: "SIM" },
    );
    expect(merged.quality).toBe("research_only");
    expect(quoteIsExecutable(merged, NOW)).toBe(false);
    expect(quoteSourceBadge(merged, NOW).label).toBe("TQ 研究");
  });

  it("跨源 tick 也不能把 unavailable 快照升级为可显示（整块切换保留锁定质量）", () => {
    const prev = quote({
      quality: "unavailable",
      last: null,
      source: "ctp",
      environment: "SIM",
    });
    const tick = {
      symbol: "rb",
      ts: "2026-11-13T09:59:55",
      last: "9999",
      source: "tq",
      quality: "sim_executable",
      environment: "SIM",
      live: true,
    } as QuoteSnapshot;
    const { quote: merged, accept } = mergeTickQuote(prev, tick, { environment: "SIM" });
    expect(accept).toBe(true);
    // 来源可整块切换，但质量锁定到新的 REST 快照为止。
    expect(merged.source).toBe("tq");
    expect(merged.quality).toBe("unavailable");
    expect(quoteDisplayLast(merged, NOW)).toBeNull();
  });

  it("未锁定质量仍按 tick 质量续接（executable → display_only 可降级）", () => {
    const prev = quote({ quality: "executable" });
    const { quote: merged } = mergeTickQuote(prev, {
      ...tickWithoutQuality,
      quality: "display_only",
    } as QuoteSnapshot);
    expect(merged.quality).toBe("display_only");
  });
});
