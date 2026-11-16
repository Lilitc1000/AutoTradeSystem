/** MANUAL_VIEW 短租状态解析：权限拒绝优先、缺字段不误报订阅/实时。 */

import { describe, expect, it } from "vitest";
import {
  MANUAL_VIEW_RENEW_MS,
  manualViewBadge,
  parseManualViewResult,
} from "../src/lib/manual_view";

describe("parseManualViewResult", () => {
  it("明确 subscribed/accepted/status 才认定为订阅中", () => {
    expect(parseManualViewResult({ subscribed: true }).state).toBe("subscribed");
    expect(parseManualViewResult({ accepted: true }).state).toBe("subscribed");
    expect(parseManualViewResult({ status: "SUBSCRIBED" }).state).toBe("subscribed");
  });

  it("permission_denied / DENIED 优先于 accepted，并给出中文下一步", () => {
    const result = parseManualViewResult({
      accepted: true,
      permission_denied: true,
      reason: "CTP_PERMISSION_DENIED",
    });
    expect(result.state).toBe("denied");
    expect(result.reason).toContain("无该合约行情权限");
  });

  it("status=denied / capability=denied 同样判为无权限", () => {
    expect(parseManualViewResult({ status: "denied" }).state).toBe("denied");
    expect(parseManualViewResult({ capability: "denied" }).state).toBe("denied");
  });

  it("会话/订阅不可用与无权限区分", () => {
    expect(parseManualViewResult({ status: "ctp_session_unavailable" }).state).toBe(
      "unavailable",
    );
    expect(parseManualViewResult({ available: false }).state).toBe("unavailable");
    expect(parseManualViewResult({ status: "rejected" }).state).toBe("unavailable");
  });

  it("空响应/未知状态按请求中处理，不宣称订阅成功", () => {
    expect(parseManualViewResult(null).state).toBe("pending");
    expect(parseManualViewResult({}).state).toBe("pending");
    expect(parseManualViewResult({ status: "SOMETHING_NEW" }).state).toBe("pending");
    expect(parseManualViewResult({ subscribed: false }).state).toBe("pending");
  });

  it("未知原因码不直接展示原文（只暴露已知行情原因）", () => {
    const result = parseManualViewResult({ status: "denied", reason: "INTERNAL_X" });
    expect(result.reason).not.toContain("INTERNAL_X");
  });
});

describe("manualViewBadge", () => {
  it("状态文案不含“实时”，避免把订阅登记误报成实时行情", () => {
    for (const state of ["pending", "subscribed", "denied", "unavailable", "error"] as const) {
      const badge = manualViewBadge(state);
      expect(badge).not.toBeNull();
      expect(badge?.label).not.toContain("实时");
      expect(badge?.note ?? "").not.toContain("实时行情");
    }
  });

  it("idle 不渲染", () => {
    expect(manualViewBadge("idle")).toBeNull();
  });

  it("续租周期为后端 TTL 的一半（60s → 30s）", () => {
    expect(MANUAL_VIEW_RENEW_MS).toBe(30_000);
  });
});
