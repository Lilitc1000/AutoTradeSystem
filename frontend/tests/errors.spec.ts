/** S-12 错误文案映射单测：界面不得出现 API 原文。 */

import { describe, expect, it } from "vitest";
import { errorText, parseError } from "../src/lib/errors";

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
