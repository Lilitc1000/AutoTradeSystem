/** S-12 错误文案映射单测：界面不得出现 API 原文。 */

import { describe, expect, it } from "vitest";
import { amendErrorText, errorText, parseError } from "../src/lib/errors";

describe("parseError", () => {
  it("登录 401：中文业务提示 + 下一步，不含 API 路径", () => {
    const info = parseError(new Error('API /login -> 401: {"detail":"用户名或密码错误"}'));
    expect(info.title).toBe("用户名或密码错误");
    expect(info.hint).toBe("请检查用户名和密码后重试");
    expect(info.status).toBe(401);
    expect(errorText(new Error('API /login -> 401: {"detail":"用户名或密码错误"}'))).not.toContain("API");
  });

  it("平仓 409：保留后端业务文案并给下一步", () => {
    const info = parseError(
      new Error("API /trading/orders -> 409: 可平量不足：rb2701 LONG 柜台可平 0 手，本次平 2 手"),
    );
    expect(info.title).toContain("可平量不足");
    expect(info.hint).toBe("请刷新持仓，按柜台可平数量调整后重试");
    expect(info.status).toBe(409);
  });

  it("新版错误体 {detail:{code,message}} 取 message/code", () => {
    const info = parseError(
      new Error('API /trading/orders/1/amend -> 504: {"detail":{"code":"CANCEL_NOT_CONFIRMED","message":"撤单未确认，请刷新后重试"}}'),
    );
    expect(info.title).toBe("撤单未确认，请刷新后重试");
    expect(info.code).toBe("CANCEL_NOT_CONFIRMED");
    expect(info.status).toBe(504);
  });

  it("404 使用状态兜底文案，不泄露资源存在性", () => {
    const info = parseError(new Error("API /accounts/9 -> 404: Not Found"));
    expect(info.title).toBe("请求的数据不存在或无权访问");
    expect(info.hint).toBe("请刷新页面后重试");
  });

  it("网络错误：无法连接服务器", () => {
    const info = parseError(new TypeError("Failed to fetch"));
    expect(info.title).toBe("无法连接服务器");
    expect(info.status).toBeNull();
  });

  it("纯前端校验中文文案原样展示，不误判为 API 错误", () => {
    const info = parseError(new Error("平仓数量超过可平量，请调整数量后重试"));
    expect(info.title).toBe("平仓数量超过可平量，请调整数量后重试");
    expect(info.hint).toBe("请刷新持仓，按柜台可平数量调整后重试");
  });

  it("无法识别的英文技术错误不直接上屏", () => {
    const info = parseError(new Error("TypeError: Cannot read properties of undefined"));
    expect(info.title).toBe("操作失败，请重试");
    expect(info.raw).toContain("TypeError");
  });
});

/** P2-18：改价/改量/撤单失败按后端 code 给中文主文案 + 下一步。 */
const amendError = (status: number, code: string, message: string) =>
  new Error(
    `API /api/trading/orders/ORD-1/amend -> ${status}: ${JSON.stringify({ detail: { code, message } })}`,
  );

describe("parseError：挂单 amend/撤单错误码（P2-18）", () => {
  it("504 CANCEL_NOT_CONFIRMED：主文案说明未重下，下一步要求刷新确认", () => {
    const info = parseError(amendError(504, "CANCEL_NOT_CONFIRMED", "cancel not confirmed"));
    expect(info.title).toBe("撤单未确认，本次未重新下单");
    expect(info.hint).toContain("不会自动重下");
    expect(info.hint).toContain("刷新挂单");
    expect(info.code).toBe("CANCEL_NOT_CONFIRMED");
  });

  it("502 REPLACE_FAILED：旧单已撤、要求手动重新下单", () => {
    const info = parseError(amendError(502, "REPLACE_FAILED", "replace failed"));
    expect(info.title).toBe("原挂单已撤销，但重新下单失败");
    expect(info.hint).toContain("手动重新下单");
    expect(errorText(amendError(502, "REPLACE_FAILED", "replace failed"))).not.toContain("API");
  });

  it("ORDER_NOT_AMENDABLE / 策略单：下一步是撤单后手动或策略重下", () => {
    const partial = parseError(amendError(409, "ORDER_NOT_AMENDABLE", "not amendable"));
    expect(partial.title).toBe("该挂单当前不可改价/改量");
    expect(partial.hint).toContain("撤单后手动重下");

    const strategy = parseError(
      amendError(409, "ORDER_NOT_AMENDABLE_STRATEGY", "strategy order"),
    );
    expect(strategy.title).toBe("策略单不支持改价/改量");
    expect(strategy.hint).toContain("由策略重新下单");
  });

  it("AMEND_* 参数类错误：按 code 给可操作下一步，不展示英文原文", () => {
    const noChange = parseError(amendError(422, "AMEND_NO_CHANGE", "no change"));
    expect(noChange.hint).toContain("修改限价或目标总数量");

    const below = parseError(
      amendError(422, "AMEND_QUANTITY_BELOW_FILLED", "quantity below filled"),
    );
    expect(below.title).toBe("目标总量必须大于已成交量");
    expect(below.hint).toContain("先撤单");

    const priceType = parseError(amendError(422, "AMEND_PRICE_TYPE", "not limit"));
    expect(priceType.hint).toContain("仅限价单可改价");

    const inProgress = parseError(
      amendError(409, "ORDER_AMEND_IN_PROGRESS", "amend in progress"),
    );
    expect(inProgress.title).toBe("该挂单正在改单处理中");
    expect(inProgress.hint).toContain("请勿重复提交");

    const publishFailed = parseError(
      amendError(500, "AMEND_CANCEL_PUBLISH_FAILED", "publish failed"),
    );
    expect(publishFailed.title).toBe("撤单请求投递失败，订单未变更");
    expect(publishFailed.hint).toContain("稍后重试");
  });

  it("后端中文 message 优先作主文案，code 只补下一步", () => {
    const info = parseError(
      amendError(504, "CANCEL_NOT_CONFIRMED", "撤单未在 10 秒内确认，原订单可能仍然有效"),
    );
    expect(info.title).toBe("撤单未在 10 秒内确认，原订单可能仍然有效");
    expect(info.hint).toContain("不会自动重下");
  });

  it("撤单 409 重复撤单：提示无需重复操作", () => {
    const info = parseError(
      new Error("API /api/trading/orders/ORD-1/cancel -> 409: 订单已撤销（重复撤单无需处理）"),
    );
    expect(info.title).toContain("订单已撤销");
    expect(info.hint).toBe("无需重复操作，请刷新挂单列表确认");
  });

  it("amendErrorText：旧后端无 code 的 504/502 仍有补偿文案", () => {
    expect(
      amendErrorText(new Error("API /api/trading/orders/ORD-1/amend -> 504: Gateway Timeout")),
    ).toContain("不会自动重下");
    expect(
      amendErrorText(new Error("API /api/trading/orders/ORD-1/amend -> 502: Bad Gateway")),
    ).toContain("手动重新下单");
  });
});
