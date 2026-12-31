/** 交易保护纯函数 / API 单测：表单校验、控制作用域、批量撤单结果与错误文案。 */

import { afterEach, describe, expect, it, vi } from "vitest";
import { tradeGuardApi } from "../src/api/trade_guard";
import { manualOrderAsyncErrorText } from "../src/components/orderStatusNotice";
import { batchCancelNotice } from "../src/features/trading-desk/lib/batch_cancel";
import {
  DEFAULT_TRADE_GUARD_CONFIG,
  approvalLabel,
  controlImpactText,
  guardOnlyErrorText,
  riskEventMessage,
  sessionDisplay,
  tradeGuardErrorText,
  validateTradeGuardApproval,
  validateTradeGuardConfig,
} from "../src/components/tradeGuard/view";
import { jsonResponse } from "./helpers/http";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("交易保护配置校验", () => {
  it("合法配置通过校验并保留所有阈值", () => {
    const result = validateTradeGuardConfig({ ...DEFAULT_TRADE_GUARD_CONFIG });
    expect(result.formError).toBeNull();
    expect(result.config).toEqual(DEFAULT_TRADE_GUARD_CONFIG);
  });

  it("非正整数 / 单笔上限 0 被拦截", () => {
    const zero = validateTradeGuardConfig({ ...DEFAULT_TRADE_GUARD_CONFIG, max_order_lots: 0 });
    expect(zero.config).toBeNull();
    expect(zero.fieldErrors.max_order_lots).toContain("大于 0 的整数");
    expect(zero.formError).toContain("单笔最大手数");

    const decimal = validateTradeGuardConfig({ ...DEFAULT_TRADE_GUARD_CONFIG, orders_per_sec_block: 1.5 });
    expect(decimal.config).toBeNull();
    expect(decimal.formError).toContain("每秒报单");
  });

  it("警告阈值大于拦截阈值被拦截且定位到拦截字段", () => {
    const result = validateTradeGuardConfig({ ...DEFAULT_TRADE_GUARD_CONFIG, orders_per_sec_warn: 21, orders_per_sec_block: 20 });
    expect(result.config).toBeNull();
    expect(result.formError).toContain("警告阈值不能大于拦截阈值");
    expect(result.fieldErrors.orders_per_sec_block).toContain("大于或等于");
  });

  it("管理员审批：勾选已确认时审批依据必填", () => {
    expect(validateTradeGuardApproval(true, "  ")).not.toBeNull();
    expect(validateTradeGuardApproval(true, "审批单-2026-001")).toBeNull();
    expect(validateTradeGuardApproval(false, "")).toBeNull();
  });
});

describe("交易保护控制文案", () => {
  it("全部暂停明确阻断开仓/平仓/保护单新报单且不会自动平仓", () => {
    const text = controlImpactText("HALT_ALL", "account", "模拟一号");
    expect(text).toContain("当前账号「模拟一号」");
    expect(text).toContain("平仓");
    expect(text).toContain("保护单");
    expect(text).toContain("不会自动平仓");
    expect(text).toContain("撤单仍然允许");
  });

  it("暂停新开仓保留平仓/减仓与撤单", () => {
    const text = controlImpactText("SUSPEND_OPEN", "global", "");
    expect(text).toContain("全局（所有账号）");
    expect(text).toContain("平仓/减仓与撤单仍然允许");
  });

  it("审批/对账/会话状态文案", () => {
    // 新语义：程序化实盘确认只阻断新开仓；平仓/减仓不因 approval 阻断。
    const unapproved = approvalLabel({ required: true, programmatic_approved: false, reference: null }, "LIVE");
    expect(unapproved).toBe("未确认（仅新开仓会被阻断）");
    expect(unapproved).not.toContain("平仓");
    expect(approvalLabel({ required: false, programmatic_approved: false, reference: null }, "SIM")).toContain("无需确认");
    expect(sessionDisplay({ status: "ready", ready: true })?.text).toBe("对账正常");
    expect(sessionDisplay({ status: "error", ready: false, error: "柜台查询失败" })?.tagType).toBe("error");
    expect(sessionDisplay({ status: "degraded" })?.text).toBe("对账降级");
    expect(sessionDisplay(undefined)).toBeNull();
  });
});

describe("批量撤单结果文案", () => {
  it("accepted 只说已提交/等待确认，不说已撤销", () => {
    const notice = batchCancelNotice({ account_id: 1, accepted: [{ order_id: "o-1", status: "CANCEL_REQUESTED" }], skipped: [] });
    expect(notice.type).toBe("success");
    expect(notice.text).toContain("撤单已提交：1 笔");
    expect(notice.text).toContain("等待柜台确认");
    expect(notice.text).not.toContain("已撤销");
  });

  it("部分跳过时展示未提交原因；全部跳过提示没有可撤挂单", () => {
    const partial = batchCancelNotice({
      account_id: 1,
      accepted: [{ order_id: "o-1", status: "CANCEL_REQUESTED" }],
      skipped: [{ order_id: "o-2", status: "FILLED", reason: "订单已终态 FILLED，无法撤单" }],
    });
    expect(partial.type).toBe("warning");
    expect(partial.text).toContain("1 笔未提交");
    expect(partial.text).toContain("订单已终态");

    const none = batchCancelNotice({ account_id: 1, accepted: [], skipped: [{ order_id: "o-2", status: "FILLED", reason: "订单已终态" }] });
    expect(none.type).toBe("warning");
    expect(none.text).toContain("没有可撤挂单");
  });
});

describe("交易保护错误文案", () => {
  it("稳定错误码 + 中文 message：主文案为后端中文，下一步指向顶栏交易保护", () => {
    const text = tradeGuardErrorText(
      new Error('API /api/trading/orders -> 409: {"detail":{"code":"TRADE_GUARD_HALT_ALL","message":"交易保护：已全部暂停，禁止新报单"}}'),
    );
    expect(text).toContain("交易保护：已全部暂停，禁止新报单");
    expect(text).toContain("顶栏「交易保护」");
    expect(text).not.toContain("API /api");
  });

  it("英文 message 用稳定 code 映射中文，不展示英文原文", () => {
    const text = tradeGuardErrorText(
      new Error('API /api/trading/orders -> 422: {"detail":{"code":"LIMIT_PRICE_TICK_INVALID","message":"limit price not aligned"}}'),
    );
    expect(text).toContain("限价未按最小变动价位对齐");
    expect(text).toContain("调整限价");
    expect(text).not.toContain("limit price");
  });

  it("合约主数据校验新码有中文文案与下一步（英文/无 message 回退；异步拒单 helper 同样识别）", () => {
    const cases: Array<[string, string, string]> = [
      ["CONTRACT_NOT_LISTED", "合约不在可交易合约列表中", "刷新合约主数据"],
      ["CONTRACT_NOT_TRADING", "该合约当前不可交易", "核对合约状态"],
      ["CONTRACT_NOT_YET_LISTED", "该合约尚未到上市日", "上市后再交易"],
      ["CONTRACT_EXPIRED", "该合约已到期", "换月到未到期合约"],
      ["LIMIT_PRICE_OUT_OF_BOUNDS", "限价超出合约涨跌停范围", "调整限价"],
      ["CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS", "报单手数超出合约允许范围", "调整后重试"],
      ["CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS", "报单手数超过合约开仓单笔上限", "减少开仓数量"],
      ["CONTRACT_OPEN_LIMIT_EXCEEDED", "当日累计开仓数量达到合约限额", "下一交易日"],
      ["CONTRACT_MASTER_UNAVAILABLE", "合约主数据暂不可用，无法校验", "刷新合约主数据"],
    ];
    for (const [code, title, hint] of cases) {
      // 英文/技术 message：用稳定 code 映射中文，不展示英文原文。
      const fromApi = tradeGuardErrorText(
        new Error(`API /api/trading/orders -> 422: {"detail":{"code":"${code}","message":"contract master validation failed"}}`),
      );
      expect(fromApi).toContain(title);
      expect(fromApi).toContain(hint);
      expect(fromApi).not.toContain("API /api");
      expect(fromApi).not.toContain("contract master validation failed");

      // 无 message（显式 code 的错误对象）：仍回退中文标题 + 下一步。
      const bare = tradeGuardErrorText(Object.assign(new Error(""), { code }));
      expect(bare).toContain(title);
      expect(bare).toContain(hint);
      expect(guardOnlyErrorText(Object.assign(new Error(""), { code }))).not.toBeNull();

      // 异步拒单 helper（REJECTED 无 msg）：同样识别新码并附错误码。
      const asyncText = manualOrderAsyncErrorText({ error_code: code, msg: null, contract: "rb2701" });
      expect(asyncText).toContain(title);
      expect(asyncText).toContain(code);
      expect(asyncText).toContain(hint);
      expect(asyncText).not.toContain("Traceback");
    }

    // 后端中文 message 优先作主文案，仍补下一步。
    const withMsg = tradeGuardErrorText(
      new Error('API /api/trading/orders -> 409: {"detail":{"code":"LIMIT_PRICE_OUT_OF_BOUNDS","message":"限价 9999 超出涨停价 3500，已拒绝"}}'),
    );
    expect(withMsg).toContain("限价 9999 超出涨停价 3500");
    expect(withMsg).toContain("调整限价");
    expect(withMsg).not.toContain("API /api");

    // 风险提示回退映射也覆盖新码。
    expect(riskEventMessage({ id: 9, ts: "", severity: "HIGH", code: "CONTRACT_EXPIRED", message: "contract expired" })).toContain("合约已到期");
    expect(riskEventMessage({ id: 10, ts: "", severity: "HIGH", code: "CONTRACT_MASTER_UNAVAILABLE", message: "master unavailable" })).toContain(
      "合约主数据暂不可用",
    );
  });

  it("柜台拒绝 BROKER_REJECTED：有/无 message 均可读，给核对与重新下单指引", () => {
    // 无 message（或英文 message）：用稳定 code 映射中文标题 + 下一步。
    const bare = tradeGuardErrorText(Object.assign(new Error(""), { code: "BROKER_REJECTED" }));
    expect(bare).toContain("柜台拒绝报单");
    expect(bare).toContain("请核对限价、交易时段、资金和持仓是否满足要求后重新下单");
    expect(bare).toContain("具体原因以柜台回报为准");
    expect(bare).not.toContain("API /api");

    const english = tradeGuardErrorText(new Error('API /api/trading/orders -> 409: {"detail":{"code":"BROKER_REJECTED","message":"broker rejected order"}}'));
    expect(english).toContain("柜台拒绝报单");
    expect(english).toContain("重新下单");
    expect(english).not.toContain("broker rejected order");

    // 有后端中文 message：优先展示柜台原因，仍补下一步，不展示 API 原文。
    const reason = "柜台拒绝报单：资金不足；请核对限价/交易时段/资金/持仓后重新下单";
    const withMsg = tradeGuardErrorText(
      new Error(`API /api/trading/orders -> 409: ${JSON.stringify({ detail: { code: "BROKER_REJECTED", message: reason } })}`),
    );
    expect(withMsg).toContain(reason);
    expect(withMsg).toContain("具体原因以柜台回报为准");
    expect(withMsg).not.toContain("API /api");

    // 异步拒单 helper（REJECTED 无/有 message）与风险提示回退同样识别。
    const asyncBare = manualOrderAsyncErrorText({ error_code: "BROKER_REJECTED", msg: null, contract: "rb2701" });
    expect(asyncBare).toContain("柜台拒绝报单");
    expect(asyncBare).toContain("BROKER_REJECTED");
    expect(asyncBare).toContain("重新下单");
    const asyncWithMsg = manualOrderAsyncErrorText({ error_code: "BROKER_REJECTED", msg: reason, contract: "rb2701" });
    expect(asyncWithMsg).toContain(reason);
    expect(asyncWithMsg).toContain("BROKER_REJECTED");
    expect(asyncWithMsg).toContain("具体原因以柜台回报为准");
    expect(riskEventMessage({ id: 11, ts: "", severity: "HIGH", code: "BROKER_REJECTED", message: "broker rejected" })).toContain("柜台拒绝报单");
  });

  it("后端阈值错误码 ORDER_DAY_BLOCKED / DUPLICATE_ORDER_BLOCKED 有专属中文与下一步", () => {
    const day = tradeGuardErrorText(
      new Error('API /api/trading/orders -> 409: {"detail":{"code":"ORDER_DAY_BLOCKED","message":"daily order limit exceeded"}}'),
    );
    expect(day).toContain("当日报单数量超过交易保护阈值");
    expect(day).toContain("当日报单数量已达保护阈值");
    expect(day).not.toContain("daily order");

    const dup = tradeGuardErrorText(
      new Error('API /api/trading/orders -> 409: {"detail":{"code":"DUPLICATE_ORDER_BLOCKED","message":"duplicate order blocked"}}'),
    );
    expect(dup).toContain("重复报单次数超过交易保护阈值");
    expect(dup).toContain("统计窗口");
    expect(dup).not.toContain("duplicate order");
  });

  it("已在前端移除的旧/不存在错误码不再被当作交易保护错误（清死映射）", () => {
    for (const dead of ["ORDER_DAILY_LIMIT_BLOCKED", "CANCEL_RATE_LIMIT", "CANCEL_DAILY_LIMIT"]) {
      const raw = `API /api/trading/orders -> 409: {"detail":{"code":"${dead}","message":"legacy code"}}`;
      expect(guardOnlyErrorText(new Error(raw))).toBeNull();
      // 非交易保护错误走原有 errorText 状态兜底，不应出现旧中文映射。
      expect(tradeGuardErrorText(new Error(raw))).not.toContain("交易保护阈值");
    }
  });

  it("实盘未确认只阻断新开仓：错误指引明确平仓/减仓与撤单不受影响", () => {
    const text = tradeGuardErrorText(
      new Error('API /api/trading/orders -> 409: {"detail":{"code":"LIVE_PROGRAMMATIC_APPROVAL_REQUIRED","message":"approval required"}}'),
    );
    expect(text).toContain("实盘程序化交易确认未完成（仅阻断新开仓）");
    expect(text).toContain("平仓/减仓与撤单不受影响");
  });

  it("风险提示回退映射覆盖后端真实事件码（ORDER_DAY_BLOCKED / DUPLICATE_ORDER_BLOCKED）", () => {
    expect(riskEventMessage({ id: 1, ts: "", severity: "HIGH", code: "ORDER_DAY_BLOCKED", message: "daily blocked" })).toContain("当日报单数量超过阈值");
    expect(riskEventMessage({ id: 2, ts: "", severity: "HIGH", code: "DUPLICATE_ORDER_BLOCKED", message: "dup blocked" })).toContain("重复报单次数超过阈值");
    expect(riskEventMessage({ id: 3, ts: "", severity: "MEDIUM", code: "CANCEL_RATE_WARN", message: "cancel warn" })).toContain("撤单不会被拒绝");
  });

  it("ack 错误码有可读中文与下一步", () => {
    const failed = tradeGuardErrorText(
      new Error('API /api/trade-guard/ack -> 503: {"detail":{"code":"TRADE_GUARD_ACK_FAILED","message":"交易保护已读状态暂不可用，请稍后重试"}}'),
    );
    expect(failed).toContain("交易保护已读状态暂不可用");
    expect(failed).toContain("未读提示会保留");
    expect(failed).not.toContain("API /api");
    const invalid = tradeGuardErrorText(
      new Error('API /api/trade-guard/ack -> 422: {"detail":{"code":"TRADE_GUARD_ACK_INVALID","message":"event_ids 不能为空"}}'),
    );
    expect(invalid).toContain("event_ids 不能为空");
    expect(invalid).toContain("刷新交易保护状态");
  });

  it("非交易保护错误沿用 errorText；guardOnlyErrorText 只返回交易保护错误", () => {
    expect(tradeGuardErrorText(new Error("API /api/trading/orders -> 409: 可平量不足"))).toContain("可平量不足");
    expect(guardOnlyErrorText(new Error("API /api/trading/orders -> 409: 可平量不足"))).toBeNull();
    const closeGuard = Object.assign(new Error("交易保护：已全部暂停，禁止新报单"), { code: "TRADE_GUARD_HALT_ALL" });
    expect(guardOnlyErrorText(closeGuard)).toContain("恢复交易");
  });
});

describe("tradeGuardApi 请求契约", () => {
  it("status 带 account_id；global 控制不带 account_id；批量撤单按范围发送", async () => {
    const calls: Array<{ url: string; method: string; body: unknown }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        calls.push({ url: String(url), method: init?.method ?? "GET", body });
        if (String(url).includes("/status")) return jsonResponse({ account_id: 1 });
        return jsonResponse({ accepted: [], skipped: [] }, String(url).includes("batch-cancel") ? 202 : 200);
      }),
    );

    await tradeGuardApi.status(9);
    await tradeGuardApi.control({ scope: "global", mode: "HALT_ALL", reason: "全局演练" });
    await tradeGuardApi.control({ scope: "account", account_id: 9, mode: "SUSPEND_OPEN", reason: "本账号暂停" });
    await tradeGuardApi.batchCancel({ account_id: 9, contract: "rb2701", reason: "user_batch_cancel_all" });
    await tradeGuardApi.batchCancel({ account_id: 9, order_ids: ["o-1", "o-2"], reason: "user_batch_cancel_selected" });
    await tradeGuardApi.updateConfig(9, DEFAULT_TRADE_GUARD_CONFIG);
    await tradeGuardApi.updateApproval(9, true, "审批单-1");

    expect(calls[0]).toMatchObject({ url: "/api/trade-guard/status?account_id=9", method: "GET" });
    expect(calls[1]?.body).toEqual({ scope: "global", mode: "HALT_ALL", reason: "全局演练" });
    expect(calls[1]?.body).not.toHaveProperty("account_id");
    expect(calls[2]?.body).toEqual({ scope: "account", account_id: 9, mode: "SUSPEND_OPEN", reason: "本账号暂停" });
    expect(calls[3]?.body).toEqual({ account_id: 9, contract: "rb2701", reason: "user_batch_cancel_all" });
    expect(calls[3]?.body).not.toHaveProperty("order_ids");
    expect(calls[4]?.body).toEqual({ account_id: 9, order_ids: ["o-1", "o-2"], reason: "user_batch_cancel_selected" });
    expect(calls[5]?.body).toEqual({ account_id: 9, config: DEFAULT_TRADE_GUARD_CONFIG });
    expect(calls[6]?.body).toEqual({ account_id: 9, approved: true, reference: "审批单-1" });
  });

  it("ack POST /api/trade-guard/ack 发送 account_id + event_ids", async () => {
    const calls: Array<{ url: string; method: string; body: unknown }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
        calls.push({ url: String(url), method: init?.method ?? "GET", body: init?.body ? JSON.parse(String(init.body)) : undefined });
        return jsonResponse({ account_id: 9, acknowledged_ids: [1, 2], unread_count: 0 });
      }),
    );
    const result = await tradeGuardApi.ack(9, [1, 2]);
    expect(calls).toEqual([{ url: "/api/trade-guard/ack", method: "POST", body: { account_id: 9, event_ids: [1, 2] } }]);
    expect(result).toMatchObject({ acknowledged_ids: [1, 2], unread_count: 0 });
  });
});
